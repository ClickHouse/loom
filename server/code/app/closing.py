"""The issues a merged change closes, as `fixes` links in the code namespace
(`server.code.domain.pr_links`): written beside the ledger, derived again for the ledger
rows that have none at the rules this build ships, and read wherever the code plane says
which changes close an issue.

The sync writes a change's links from its full description right after its ledger row
(`record`). The pass's catch-up (`catch_up`) derives the rest: rows another build wrote,
rows whose links failed, and every row once the rules change. Each owner's derivation
record holds the ledger version and the rules' digest it was read at, so a row is derived
once per version. A description the ledger holds cut at `BODY_EXCERPT_CHARS` is read again
from the forge, a bounded number a pass, so a reference past the cut is never dropped.

The readers read the code namespace's own strong links (`item_links_read.owned_ends`).
A caller's read (`as_caller`) also takes the strong `fixes` links a `github` knowledge
source states for the same repository in the namespaces the caller reads; an answer kept
for every caller of the namespace never does.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Final, Literal

from server.auth.context import current_auth
from server.code.domain import pr_links
from server.code.domain.index.repos import repo_for_namespace
from server.code.domain.pr_lexemes import BODY_EXCERPT_CHARS
from server.core.ch import query_tag
from server.core.hashing import sha256_text
from server.identity.app.namespace_ontology import load_relations
from server.knowledge.app import item_links_read, item_links_write
from server.knowledge.domain.item_links import Authority, ItemRef
from server.knowledge.domain.source_profile import digest_parts
from server.memory.domain.pr_block import strip_block
from server.observability import degradations
from server.settings import settings

logger = logging.getLogger(__name__)

CATCH_UP_ROWS: Final = 500  # not a setting: one pass's share of an entry's stale changes
REFETCH_PER_PASS: Final = 50  # not a setting: full descriptions read per entry per pass
# not a setting: the links of one end a caller's read of a source's links gathers
SOURCE_LINKS_READ: Final = 64
# The entry state that holds the ledger generation and rules digest the last complete
# catch-up read: an unchanged ledger costs one aggregate read a pass.
STATE_KEY: Final = "pr_links:generation"
CATCH_UP_TAG: Final = "worker.code_pr_history.closing_catch_up"
# The PR sources a capped description is read again from.
_FORGES: Final = ("github", "forgejo")

MergedPrFetch = Callable[[Any, int], Awaitable[Any]]


def _owned(cfg: Any, row: Mapping[str, Any], body: str) -> item_links_write.Asserted:
    """The links of one ledger row: none for a tombstoned change, which retracts them."""
    change = pr_links.change_address(cfg.repo, int(row["pr_number"]))
    refs = [] if row.get("tombstoned_at") else pr_links.closing_refs(body, repository=cfg.repo)
    item = ItemRef(
        cfg.org,
        cfg.namespace,
        pr_links.owner_of(change),
        int(row["version"]),
        pr_links.CODE_SOURCE_KEY,
    )
    return item_links_write.Asserted(
        item, pr_links.assertions(change, refs), content_sha256=sha256_text(body)
    )


async def _write(owned: Sequence[item_links_write.Asserted], digest: str) -> None:
    await item_links_write.assert_batch(
        owned,
        writer=pr_links.CLOSING_WRITER,
        asserters=pr_links.ASSERTER_CLASS,
        digests={pr_links.DIGEST_CLASS: digest},
    )


async def record(cfg: Any, rows: Sequence[Mapping[str, Any]], bodies: Mapping[int, str]) -> None:
    """The closing links of the ledger rows just inserted, from the full descriptions the
    sync read (`bodies`, by number; a row without one reads its excerpt). Never raises:
    the next `catch_up` derives a row whose links were not written."""
    if not rows:
        return
    try:
        if not await item_links_write.links_open():
            return  # every replica runs the link writers first; catch_up derives these
        owned = [
            _owned(cfg, r, bodies.get(int(r["pr_number"]), str(r.get("body_excerpt") or "")))
            for r in rows
        ]
        await _write(owned, pr_links.rules_digest())
    except Exception as e:  # noqa: BLE001 — the ledger write stands; catch_up derives these rows again
        logger.warning(
            "code_pr_history: closing links for %s deferred: %s", cfg.label, type(e).__name__
        )


def _current(d: item_links_read.Derivation | None, row: Any, digest: str) -> bool:
    """Whether the record `d` holds the links of the ledger row `row` at `digest`."""
    if d is None or d.revision != row.version:
        return False
    if row.tombstoned and d.state != "retracted":
        return False
    return digest_parts(d.digest).get(pr_links.DIGEST_CLASS) == digest


async def catch_up(cfg: Any, repo: Any, merged_pr: MergedPrFetch) -> int:
    """Derive the closing links of the entry's ledger rows whose record is missing, older
    than the row or read by other rules: CATCH_UP_ROWS a pass in number order, a capped
    description read again through `merged_pr` (the worker's forge read) up to
    REFETCH_PER_PASS times, the rest of them waiting for the next pass. The changes
    derived. Once none is left, the ledger generation is kept, and a pass that finds it
    unchanged reads nothing more."""
    from server.clients.github import GitHubError, RateLimited

    with query_tag(CATCH_UP_TAG):
        if not await item_links_write.links_open():
            return 0
        org, ns = cfg.org, cfg.namespace
        digest = pr_links.rules_digest()
        count, total = await repo.pr_history_generation(org, ns)
        mark = f"{digest}:{count}:{total}"
        if await repo.get_state(org, ns, STATE_KEY) == mark:
            return 0
        done = await item_links_read.derivations(org, ns, pr_links.change_prefix(cfg.repo))
        stale = [
            r
            for r in await repo.pr_versions(org, ns)
            if not _current(
                done.get(pr_links.owner_of(pr_links.change_address(cfg.repo, r.pr_number))),
                r,
                digest,
            )
        ]
        rows = await repo.bodies_for(org, ns, [r.pr_number for r in stale[:CATCH_UP_ROWS]])
        texts = {n: str(r.get("body_excerpt") or "") for n, r in rows.items()}
        capped = sorted(
            n
            for n, r in rows.items()
            if len(texts[n]) >= BODY_EXCERPT_CHARS and not r.get("tombstoned_at")
        )
        waiting: set[int] = set()
        if cfg.pr_source in _FORGES:
            waiting = set(capped[REFETCH_PER_PASS:])
            for i, n in enumerate(capped[:REFETCH_PER_PASS]):
                try:
                    pr = await merged_pr(cfg, n)
                except RateLimited:
                    waiting.update(capped[i:REFETCH_PER_PASS])
                    break
                except GitHubError as e:
                    # The ledger's excerpt is the text this change has: a forge that no
                    # longer serves it would hold it back every pass.
                    logger.info(
                        "code_pr_history: %s #%d read from its excerpt: %s", cfg.label, n, e
                    )
                    continue
                if pr is not None:
                    texts[n] = strip_block(pr.body)
        owned = [_owned(cfg, r, texts[n]) for n, r in rows.items() if n not in waiting]
        await _write(owned, digest)
        left = len(stale) - len(owned)
        if not left:
            await repo.set_state(org, ns, STATE_KEY, mark)
        if owned or left:
            logger.info(
                "code_pr_history: %s closing links: %d changes derived, %d waiting for a full "
                "body, %d stale left",
                cfg.label,
                len(owned),
                len(waiting),
                left,
            )
        return len(owned)


async def _source_ends(
    org: str, ns: str, addresses: Sequence[str], direction: Literal["out", "in"]
) -> dict[str, list[str]]:
    """The other ends, as stored, of the strong `fixes` links the caller reads at each of
    `addresses` in the namespaces a read of `ns` takes, under the one authority rule: a
    link whose owner the caller cannot read is dropped and counted nowhere."""
    scope = await item_links_read.scope_for(org, ns)
    skip = (await load_relations(org, ns)).derived_names
    keyed = await item_links_read.with_keys(
        org, [item_links_read.SeedRef(ns, a, a, ns, ()) for a in addresses]
    )
    # The ends are the code plane's numbers, not documents the caller was served: the
    # seeds name no stored item, so the owner of every link is checked.
    seeds = [dataclasses.replace(k, namespace="", source_uri="") for k in keyed if k.keys]
    terms = item_links_read.authority_terms(scope, "strong")
    out: dict[str, list[str]] = {}
    step = max(1, int(settings.knowledge_links_traverse_max_seeds))
    for i in range(0, len(seeds), step):
        got = await item_links_read.node_links(
            scope,
            seeds[i : i + step],
            ((pr_links.RELATION, direction),),
            terms,
            SOURCE_LINKS_READ,
            hub_degree=settings.knowledge_links_hub_degree,
            skip=skip,
            ends="stored",
        )
        for seed, links in got.items():
            out.setdefault(seed.address, []).extend(link.other_address for link in links.links)
    return out


async def _numbers(
    org: str,
    ns: str,
    numbers: Sequence[int],
    *,
    direction: Literal["out", "in"],
    as_caller: bool,
) -> dict[int, list[int]]:
    """number -> the sorted numbers at the other end of its strong `fixes` links, in the
    namespace's repository: from a change (`out`) to the issues it closes, or to an
    issue (`in`) from the changes that close it."""
    cfg = repo_for_namespace(org, ns)
    nums = sorted({int(n) for n in numbers if int(n) > 0})
    if cfg is None or not nums:
        return {}
    end = pr_links.change_address if direction == "out" else pr_links.issue_address
    other = pr_links.issue_number if direction == "out" else pr_links.change_number
    ends = {end(cfg.repo, n): n for n in nums}
    found: dict[int, set[str]] = {n: set() for n in nums}
    own = await item_links_read.owned_ends(
        org,
        ns,
        list(ends),
        relation=pr_links.RELATION,
        direction=direction,
        asserters=pr_links.ASSERTER_CLASS,
        authority=Authority.STRONG,
    )
    for address, got in own.items():
        if address in ends:
            found[ends[address]].update(e.other_address for e in got)
    if as_caller and cfg.pr_source == "github" and current_auth() is not None:
        for address, others in (await _source_ends(org, ns, list(ends), direction)).items():
            if address in ends:
                found[ends[address]].update(others)
    out: dict[int, list[int]] = {}
    for n, addresses in found.items():
        hits = {m for a in addresses if (m := other(a, cfg.repo)) is not None}
        if hits:
            out[n] = sorted(hits)
    return out


async def closing_changes(
    org: str, ns: str, issues: Sequence[int], *, as_caller: bool = False
) -> dict[int, list[int]]:
    """issue -> the numbers of the namespace's repository's changes with a strong `fixes`
    link to it, the issues with none absent. `as_caller`: the strong links of the
    `github` sources the caller reads too, for an answer only this caller is served."""
    return await _numbers(org, ns, issues, direction="in", as_caller=as_caller)


async def closed_issues(
    org: str, ns: str, changes: Sequence[int], *, as_caller: bool = False
) -> dict[int, list[int]]:
    """change -> the numbers of the namespace's repository's issues it has a strong
    `fixes` link to, the changes with none absent; `as_caller` as for
    `closing_changes`."""
    return await _numbers(org, ns, changes, direction="out", as_caller=as_caller)


async def attach(
    org: str, ns: str, rows: list[dict[str, Any]], *, as_caller: bool = False
) -> list[dict[str, Any]]:
    """`rows`, ledger rows of the namespace, each with `linked_issues` set, in place, to
    the issues it closes (`closed_issues`, one read for them all). A read that fails
    leaves every list empty and notes the answer partial."""
    if not rows:
        return rows
    try:
        closed = await closed_issues(
            org, ns, [int(r.get("pr_number") or 0) for r in rows], as_caller=as_caller
        )
    except Exception as e:  # noqa: BLE001 — the changes stand without the issues they close
        degradations.partial("code_index", "closing_links_unread", e)
        logger.info("code: closing links unread: %s", type(e).__name__)
        closed = {}
    for r in rows:
        r["linked_issues"] = closed.get(int(r.get("pr_number") or 0), [])
    return rows


__all__ = [
    "CATCH_UP_ROWS",
    "REFETCH_PER_PASS",
    "STATE_KEY",
    "attach",
    "catch_up",
    "closed_issues",
    "closing_changes",
    "record",
]
