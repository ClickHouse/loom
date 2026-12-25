"""Which merged changes close an issue, read from links
(docs/features/code-index/history-and-prs.md#which-changes-close-an-issue).

Each change the ledger writes states the issues its description closes as `fixes` links
(`pr_links`): `record` writes them beside the ledger rows a sync inserts, from the full
descriptions it fetched, and `catch_up` derives every change whose derivation record is
not current, the rows an older build or a failed `record` wrote among them, from the stored
excerpt, or from the full description read again when the excerpt was cut. The readers,
`closing_changes` and `closed_issues`, read the code plane's own strong links at their
stored authority, and for a caller also the strong `fixes` links a `github` source states
in the namespaces the caller reads, under the one authority rule; a link whose owner the
caller cannot read is dropped and counted nowhere. `attach` sets each ledger row's
`linked_issues` from them, so every reader of that key renders closure from links.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any, Final, Literal

from server.auth.context import current_auth
from server.auth.machines import fleet_at_cached
from server.code.domain import pr_links
from server.code.domain.index.repos import repo_for_namespace
from server.code.domain.pr_lexemes import BODY_EXCERPT_CHARS
from server.core.ch import plain_reads, query_step_tag
from server.core.hashing import sha256_text
from server.identity.app.namespace_ontology import load_relations
from server.knowledge.app import item_links_read, item_links_write
from server.knowledge.domain.item_links import LINK_STORE_MIGRATION, Authority, ItemRef
from server.knowledge.domain.source_profile import digest_parts
from server.memory.domain.pr_block import strip_block
from server.observability import degradations
from server.settings import settings

logger = logging.getLogger("loom.workers.code_pr_history")

# not a setting: the stale changes one pass derives per entry
CATCH_UP_ROWS: Final = 500
# not a setting: the full descriptions one pass reads again per entry, from the forge's budget
REFETCH_PER_PASS: Final = 50
# The ledger generation and rules digest the last complete catch-up read.
STATE_KEY: Final = "pr_links:generation"
# not a setting: the links one read of an issue's or a change's closure gathers per end
_LINKS_READ: Final = 64
# The stored pairs a closure is read at: a `fixes` link from the change to the issue.
_AT_ISSUE: Final = (("fixes", "in"),)
_AT_CHANGE: Final = (("fixes", "out"),)

# A change's full description by number; None when the forge holds no merged change.
Refetch = Callable[[int], Awaitable[Any]]


# ---- writing ------------------------------------------------------------------------


def _owned(cfg: Any, row: Mapping[str, Any], body: str) -> item_links_write.Asserted:
    """What change `row` of the ledger states: its closing links from `body`, none for a
    tombstoned row, owned at its owner address and the row's version."""
    change = pr_links.change_address(cfg.repo, int(row["pr_number"]))
    refs = () if row.get("tombstoned_at") else pr_links.closing_refs(body, repository=cfg.repo)
    item = ItemRef(
        cfg.org,
        cfg.namespace,
        pr_links.owner_of(change),
        int(row["version"]),
        pr_links.CODE_SOURCE_KEY,
    )
    links = pr_links.assertions(
        change, refs, repository=cfg.repo, author=str(row.get("author") or "")
    )
    return item_links_write.Asserted(item, links, content_sha256=sha256_text(body))


async def _assert(owned: Sequence[item_links_write.Asserted]) -> None:
    await item_links_write.assert_batch(
        owned,
        writer=pr_links.CLOSING_WRITER,
        asserters=pr_links.ASSERTER_CLASS,
        record_digests={pr_links.CLOSING_CLASS: pr_links.rules_digest()},
    )


async def record(cfg: Any, rows: Sequence[Mapping[str, Any]], bodies: Mapping[int, str]) -> None:
    """The closing links of the ledger `rows` a sync just inserted, from the full
    descriptions it fetched (`bodies`, by number), else from a row's excerpt. Never raises:
    the ledger write stands, and `catch_up` derives what this did not write."""
    if not rows or not await item_links_write.links_open():
        return
    try:
        await _assert(
            [_owned(cfg, r, bodies.get(int(r["pr_number"]), r["body_excerpt"])) for r in rows]
        )
    except Exception as e:  # noqa: BLE001 — the ledger write stands; the catch-up derives these
        logger.warning(
            "code_pr_history: closing links for %s deferred: %s", cfg.label, type(e).__name__
        )


def _current(d: item_links_read.Derivation | None, version: int, digest: str) -> bool:
    """Whether a change's record holds the ledger row's version under this rules digest."""
    return (
        d is not None
        and d.revision == version
        and digest_parts(d.digest).get(pr_links.CLOSING_CLASS) == digest
    )


async def catch_up(cfg: Any, repo: Any, refetch: Refetch | None = None) -> int:
    """Derive the closing links of the entry's changes whose derivation record is not
    current, CATCH_UP_ROWS a pass in number order: those an older build or a failed
    `record` wrote, a rewritten or tombstoned row, and every change after a rules change.
    An excerpt cut at BODY_EXCERPT_CHARS is read in full again through `refetch`, at most
    REFETCH_PER_PASS a pass, the rest waiting for the next; without `refetch` (an entry
    with no forge) the excerpt is all the text there is. Once nothing is left the
    ledger's generation is kept, so an unchanged ledger costs one aggregate read a pass.
    How many changes it derived."""
    if "/" not in cfg.repo:
        return 0
    with query_step_tag("closing_catch_up"):
        if not await item_links_write.links_open():
            return 0
        org, ns = cfg.org, cfg.namespace
        digest = pr_links.rules_digest()
        rows, total = await repo.pr_history_generation(org, ns)
        mark = f"{digest}:{rows}:{total}"
        if await repo.get_state(org, ns, STATE_KEY) == mark:
            return 0
        versions = await repo.pr_versions(org, ns)
        done = await item_links_read.derivations(org, ns, pr_links.change_prefix(cfg.repo))

        def owner(n: int) -> str:
            return pr_links.owner_of(pr_links.change_address(cfg.repo, n))

        stale = [
            v for v in versions if not _current(done.get(owner(v.pr_number)), v.version, digest)
        ]
        stored = await repo.bodies_for(org, ns, [v.pr_number for v in stale[:CATCH_UP_ROWS]])
        full, waiting = await _full_bodies(cfg, stored, refetch)
        owned = [
            _owned(cfg, row, full.get(n, str(row["body_excerpt"])))
            for n, row in stored.items()
            if n not in waiting
        ]
        if owned:
            await _assert(owned)
        if len(owned) == len(stale):
            await repo.set_state(org, ns, STATE_KEY, mark)
        logger.info(
            "code_pr_history: %s closing links: %d changes derived, %d waiting for a full "
            "description, %d stale left",
            cfg.label,
            len(owned),
            len(waiting),
            len(stale) - len(owned),
        )
        return len(owned)


async def _full_bodies(
    cfg: Any, stored: Mapping[int, Mapping[str, Any]], refetch: Refetch | None
) -> tuple[dict[int, str], set[int]]:
    """The full descriptions of the live changes of `stored` whose excerpt was cut, read
    again through `refetch`, REFETCH_PER_PASS at most, and the cut ones left waiting. A
    forge error stops the reads: the rest wait for the next pass."""
    from server.clients.github import GitHubError

    if refetch is None:
        return {}, set()
    cut = [
        n
        for n, row in stored.items()
        if not row.get("tombstoned_at") and len(str(row["body_excerpt"])) >= BODY_EXCERPT_CHARS
    ]
    full: dict[int, str] = {}
    for n in cut[:REFETCH_PER_PASS]:
        try:
            pr = await refetch(n)
        except GitHubError as e:
            logger.info("code_pr_history: %s description #%d unread: %s", cfg.label, n, e)
            break
        full[n] = strip_block(pr.body) if pr is not None else str(stored[n]["body_excerpt"])
    return full, set(cut) - set(full)


# ---- reading ------------------------------------------------------------------------


async def _readable(
    org: str, ns: str, addresses: Sequence[str], pairs: Sequence[tuple[str, str]]
) -> dict[str, list[str]]:
    """The other end, as stored, of each strong `fixes` link at each of `addresses` the
    caller reads: in the scope of a links read addressed to `ns`, under the one authority
    rule, whose owner the caller may read. {} with no caller (a worker reads no one's
    reach), before every replica reads the link tables, and when the read fails, which
    is noted."""
    if current_auth() is None or not addresses or not await fleet_at_cached(LINK_STORE_MIGRATION):
        return {}
    try:
        with plain_reads():
            scope = await item_links_read.scope_for(org, ns)
            skip = (await load_relations(org, ns)).derived_names
            refs = [item_links_read.SeedRef(ns, a, a, ns, ()) for a in addresses]
            # No item is stored at an end: the owner of every link is checked.
            seeds = [
                dataclasses.replace(s, namespace="", source_uri="")
                for s in await item_links_read.with_keys(org, refs)
                if s.keys
            ]
            got = await item_links_read.node_links(
                scope,
                seeds,
                pairs,
                item_links_read.authority_terms(scope, "strong"),
                _LINKS_READ,
                hub_degree=settings.knowledge_links_hub_degree,
                skip=skip,
                ends="stored",
            )
    except Exception as e:  # noqa: BLE001 — a source's links add to the code plane's own
        degradations.partial("knowledge", "closing_links_dropped", e)
        logger.info("code closure: a source's links unread (%s)", type(e).__name__)
        return {}
    return {seed.address: [link.other_address for link in nl.links] for seed, nl in got.items()}


async def _closure(
    org: str,
    ns: str,
    numbers: Sequence[int],
    *,
    address: Callable[[str, int], str],
    direction: Literal["out", "in"],
    pairs: Sequence[tuple[str, str]],
    changes: bool,
) -> dict[int, list[int]]:
    """number -> the sorted numbers at the other end of the strong `fixes` links at the
    address of each of `numbers` in the namespace's repository: the code plane's own
    links, and for a caller a source's it reads. Empty lists for a namespace with no
    repository."""
    wanted = list(dict.fromkeys(int(n) for n in numbers if int(n) > 0))
    entry = repo_for_namespace(org, ns)
    if not wanted or entry is None or "/" not in entry.repo:
        return {n: [] for n in wanted}
    ends = {address(entry.repo, n): n for n in wanted}
    own = await item_links_read.owned_ends(
        org,
        ns,
        list(ends),
        relation=pr_links.CLOSING_RELATION,
        direction=direction,
        asserters=pr_links.ASSERTER_CLASS,
        authority=Authority.STRONG,
    )
    theirs = await _readable(org, ns, list(ends), pairs)
    out: dict[int, list[int]] = {}
    for end, n in ends.items():
        others = [e.other_address for e in own.get(end, ())] + theirs.get(end, [])
        out[n] = sorted(pr_links.numbers_in(others, entry.repo, changes=changes))
    return out


async def closing_changes(org: str, ns: str, issues: Sequence[int]) -> dict[int, list[int]]:
    """issue -> the numbers of the namespace repository's changes with a strong `fixes`
    link to it, sorted."""
    return await _closure(
        org,
        ns,
        issues,
        address=pr_links.issue_address,
        direction="in",
        pairs=_AT_ISSUE,
        changes=True,
    )


async def closed_issues(org: str, ns: str, changes: Sequence[int]) -> dict[int, list[int]]:
    """change -> the numbers of the namespace repository's issues it closes by a strong
    `fixes` link, sorted."""
    return await _closure(
        org,
        ns,
        changes,
        address=pr_links.change_address,
        direction="out",
        pairs=_AT_CHANGE,
        changes=False,
    )


async def attach(org: str, ns: str, rows: Iterable[dict[str, Any]]) -> None:
    """Set `linked_issues` on each ledger row of `rows` (by `pr_number`) to the issues it
    closes (`closed_issues`), in one read for them all. A failed read leaves every list
    empty and is noted."""
    rows = list(rows)
    try:
        closed = await closed_issues(org, ns, [int(r.get("pr_number") or 0) for r in rows])
    except Exception as e:  # noqa: BLE001 — closure adds to a ledger row and never gates it
        degradations.partial("code_index", "closure_dropped", e)
        logger.info("code closure: unread (%s)", type(e).__name__)
        closed = {}
    for r in rows:
        r["linked_issues"] = closed.get(int(r.get("pr_number") or 0), [])
