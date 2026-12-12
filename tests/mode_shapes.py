"""What a Postgres-mode request may send to ClickHouse, as data the statement-shape test
checks (`tests/integration/test_write_statement_shapes.py`).

A Postgres-mode request path sends no KeeperMap statement, no FINAL point read and no
ClickHouse-only step (docs/architecture/storage-authority.md, "No impact between
modes"). Each statement of a request that could be one is *flagged* with a target:

- `keeper:<table>`: a statement on a KeeperMap table; one on a lease name in
  `loom._migration_lock` is `keeper:<prefix>/`, by the name's first segment (an insert
  sends its names as data and is flagged by the request's other statements on them);
- `final:<table>`: a SELECT that reads the table with FINAL;
- `seq:<table>@<site>`: each table a sequentially consistent read reads, with the code
  that asked for the read (the server's `LOOM_CH_LOG_COMMENT_SEQ_SITE` writes it into
  `log_comment`). A sequential FINAL read is flagged this way alone.

The read of a registry a process refreshes by time is not flagged: whichever request
comes first after its period sends it. The test makes one such read, the blacklist's
version watermark, part of every write it reads, and flags it.

Every flagged target of an op must match an entry for that op: `P_ALLOWED` names the
change that takes the statement off the path and the release it lands in, `P_KEPT` a
statement the property keeps for good, and why. Over every request the test sent for an
op (`problems`):

- *unlisted*: a target no entry of the op names fails;
- *stale*: an entry whose target the op sent in no request fails, so the change that
  takes a statement off the path deletes its entry;
- *expired*: a `P_ALLOWED` entry whose release the build has reached fails.

Releases are offsets from release N, the first after v1.4.2.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from server.core.ch_statement_text import statement_shape

# The last release before N, and the numbers of N+1, N+2, ... as they are cut: a build
# above the first is at N or later, and at N+k once it reaches the k-th of the others.
LAST_BEFORE_N = (1, 4, 2)
AFTER_N: tuple[tuple[int, int, int], ...] = ()


@dataclass(frozen=True)
class Allowed:
    """A flagged target the ops may send until `release`, when `item` has removed it."""

    ops: tuple[str, ...]
    target: str
    item: str
    release: str


@dataclass(frozen=True)
class Kept:
    """A flagged target the property keeps on the ops' path, for `reason`."""

    ops: tuple[str, ...]
    target: str
    reason: str


def _seq(site: str, *tables: str) -> list[str]:
    return [f"seq:{t}@{site}" for t in tables]


def _allowed(ops: tuple[str, ...], targets: list[str], item: tuple[str, str]) -> list[Allowed]:
    return [Allowed(ops, t, *item) for t in targets]


def _kept(ops: tuple[str, ...], targets: list[str], reason: str) -> list[Kept]:
    return [Kept(ops, t, reason) for t in targets]


_SET = ("memory.set", "memory.set.if_match", "memory.pin")
# A proposal skips the review policy and the suite holds, and checks its citations.
_PROPOSED = "memory.set.proposed"
_UPDATE = ("memory.update", "memory.update_by_id")
_REDACT = ("memory.redact", "memory.redact.promoted")

# The changes that take statements off the path, with the release each lands in.
_BRANCHES = ("Postgres-mode branches of ClickHouse-only reads", "N")
_PUBLICATION_FENCES = ("deliveries sent without publication fences", "N+1")
_KEY_LEASES = ("key writes locked by their Postgres head alone", "N+1")
_WRITE_KEYS = ("search read-your-writes decided by the barrier alone", "N+1")
_GRAPH_MARKS = ("graph marks in Postgres", "N+1")
_SUITES = ("regression suites in Postgres", "N+1")
_SETTINGS = ("namespace settings and identity rows read from Postgres", "N+1")
_GRANTS = ("grants read from Postgres", "N+1")
_SOURCE_CLAIMS = ("knowledge source claims as Postgres leases", "N+2")
_FENCED_SENDS = ("sends without a delivery routed through deliveries", "N+2")
_ERASURE_LEDGER = ("an erasure ledger in Postgres", "N+2")
_HEADS = ("document, shared-row and conflict-allowlist heads in Postgres", "N+2")
_ENTITY_MAP = ("entity map counts and key reads in Postgres", "N+3")

# Why the property keeps a statement.
_SCAN = "a scan of a projection or of rows only ClickHouse holds"
_REWRITE = "a rewrite read: ClickHouse rows the write then tombstones or redacts"
_CH_ROWS = "a sequential read of rows ClickHouse holds in both modes"
_BARRIER = "the barrier's read: rows Postgres committed, on every replica"

P_ALLOWED: tuple[Allowed, ...] = (
    *_allowed(("memory.set", _PROPOSED), ["keeper:graph_projections"], _GRAPH_MARKS),
    *_allowed(
        ("memory.set.if_match", "memory.pin", "memory.delete_version"),
        ["keeper:memory_key/"],
        _KEY_LEASES,
    ),
    *_allowed(("memory.delete",), ["keeper:memory_refusal/"], _PUBLICATION_FENCES),
    *_allowed(
        ("memory.promote", "memory.demote", "erasure.request.user_id"),
        ["keeper:memory_refusal/"],
        _FENCED_SENDS,
    ),
    *_allowed(("knowledge.restore",), ["keeper:knowledge-source:"], _SOURCE_CLAIMS),
    *_allowed(("memory.search",), ["keeper:namespace_write_keys"], _WRITE_KEYS),
    *_allowed(
        (*_SET, _PROPOSED, *_UPDATE, "memory.promote", "memory.search"),
        ["final:namespaces"],
        _SETTINGS,
    ),
    *_allowed((*_SET, _PROPOSED, *_UPDATE, "memory.promote"), ["final:namespace_types"], _SETTINGS),
    # The review policy's read, by its caller, and bulk_set's settings reads.
    *_allowed(_SET, _seq("memory.app.write._review_outcome", "namespaces"), _SETTINGS),
    *_allowed(_UPDATE, _seq("memory.app.update._commit_revision", "namespaces"), _SETTINGS),
    *_allowed(
        ("memory.amend",), _seq("memory.app.amend.handle_memory_amend", "namespaces"), _SETTINGS
    ),
    *_allowed(
        ("memory.bulk_set",),
        [
            *_seq("memory.app.bulk_set._bulk_review", "namespaces"),
            *_seq("memory.app.bulk_set._bulk_phases", "namespaces", "namespace_types"),
        ],
        _SETTINGS,
    ),
    *_allowed(
        ("memory.promote",),
        _seq("memory.app.review_routes.refuse_non_person", "namespaces"),
        _SETTINGS,
    ),
    *_allowed(
        (*_SET, *_UPDATE, "memory.amend", "memory.bulk_set", "memory.promote"),
        _seq("memory.app.suite_holds.read_required", "knowledge_suites"),
        _SUITES,
    ),
    *_allowed(
        ("knowledge.add", "knowledge.restore"),
        _seq("knowledge.app.document_gate.admit", "knowledge_suites"),
        _SUITES,
    ),
    *_allowed((*_SET, _PROPOSED, *_UPDATE), ["final:conflict_allowlist"], _HEADS),
    *_allowed(("knowledge.add", "knowledge.search"), ["final:documents"], _HEADS),
    *_allowed(
        ("memory.demote",), ["final:shared", *_seq("memory.app.promote._demote", "shared")], _HEADS
    ),
    *_allowed((*_SET, _PROPOSED, *_UPDATE), ["final:entity_canonical_map"], _ENTITY_MAP),
    *_allowed(
        ("knowledge.restore",),
        _seq("erasure.store.ledger.unfinished_reaching", "erasure_requests"),
        _ERASURE_LEDGER,
    ),
    *_allowed(("knowledge.search",), ["final:namespace_grants"], _GRANTS),
    # The blacklist's version watermark: a write under Postgres learns that the patterns
    # moved from its policy generation.
    *_allowed(
        (*_SET, _PROPOSED, *_UPDATE, "memory.amend", "memory.bulk_set"),
        _seq("memory.app.blacklist_guard._current_version", "blacklist_version"),
        _BRANCHES,
    ),
    # A read of the document head right after the caller's own write, and of the heads a
    # proposal cites.
    *_allowed(
        (_PROPOSED,),
        _seq("knowledge.app.document_reads.document_heads", "documents"),
        _BRANCHES,
    ),
    *_allowed(
        ("knowledge.get",),
        _seq("knowledge.app.document_reads._ordinary_get_row", "documents"),
        _BRANCHES,
    ),
    *_allowed(
        ("knowledge.delete",),
        _seq("knowledge.app.writes.handle_knowledge_delete", "documents"),
        _BRANCHES,
    ),
    *_allowed(
        ("knowledge.restore",), _seq("knowledge.app.restore._restore", "documents"), _BRANCHES
    ),
)

P_KEPT: tuple[Kept, ...] = (
    *_kept((*_UPDATE, "memory.promote"), ["final:memory_embeddings"], _SCAN),
    *_kept(("memory.promote",), ["final:shared"], _SCAN),
    *_kept(("memory.delete", "memory.demote", *_REDACT), ["final:memory_embeddings"], _REWRITE),
    *_kept(_REDACT, ["final:memory", "final:memory_chunks"], _REWRITE),
    *_kept(
        ("memory.delete",), _seq("memory.app.set_chunks._key_chunks", "memory_chunks"), _REWRITE
    ),
    *_kept(
        _REDACT,
        [
            *_seq("memory.app.curation._kept_set_chunks", "memory_chunks"),
            *_seq("memory.app.curation._scrub_shared_copies", "shared", "shared_versions"),
            *_seq("memory.store.redaction.delete_code_answers_by_key", "code_answers"),
        ],
        _REWRITE,
    ),
    *_kept(
        ("memory.redact.promoted",),
        _seq(
            "memory.store.redaction.scrub_shared_copies",
            "memory_embeddings",
            "shared",
            "shared_versions",
        ),
        _REWRITE,
    ),
    # The verdict's peers, the triples a revision links, a batch's keepers, and the
    # chunks, datasets and supersessions of a document.
    *_kept(
        (*_SET, _PROPOSED),
        _seq("memory.app.set_commit._pg_peer_rows", "memory_embeddings"),
        _CH_ROWS,
    ),
    *_kept(
        ("memory.set.if_match", "memory.pin", *_UPDATE),
        _seq(
            "memory.app.triple_projections.linked_triples", "entity_triple_rows", "entity_triples"
        ),
        _CH_ROWS,
    ),
    *_kept(
        ("memory.bulk_set",),
        [
            *_seq("memory.app.bulk_set._bulk_identity_dupes", "memory"),
            *_seq("memory.app.bulk_set._bulk_phases", "memory_embeddings"),
        ],
        _CH_ROWS,
    ),
    *_kept(
        ("knowledge.delete",),
        _seq(
            "knowledge.app.writes.handle_knowledge_delete",
            "chunks",
            "datasets",
            "chunk_supersessions",
        ),
        _CH_ROWS,
    ),
    *_kept(
        ("knowledge.restore",),
        _seq("knowledge.app.restore._restore", "chunks", "chunk_supersessions"),
        _CH_ROWS,
    ),
    *_kept(
        ("memory.list",),
        _seq("memory.app.query.handle_memory_list", "memory", "memory_usage_totals"),
        _BARRIER,
    ),
    *_kept(
        ("memory.search",),
        _seq(
            "memory.app.search.handler._admit",
            "memory",
            "memory_belief_sources",
            "memory_chunks",
            "memory_code_links",
            "memory_embeddings",
            "memory_reinforcement",
            "session_summaries",
            "shared",
        ),
        _BARRIER,
    ),
)

_FINAL = re.compile(r"\bloom\.(\w+)(?:\s+AS\s+\w+)?\s+FINAL\b", re.IGNORECASE)
_LEASE = re.compile(r"'([A-Za-z0-9_-]+[/:])")
_SITE = re.compile(r"\bseq@(\S+)")
LEASES = "loom._migration_lock"


def release_offset(release: str) -> int:
    """`N` -> 0, `N+2` -> 2: a release as an offset from N."""
    base, _, plus = release.partition("+")
    if base != "N":
        raise ValueError(f"a release is N or N+<k>, not {release!r}")
    return int(plus or 0)


def build_offset(version: str) -> int:
    """The build's release as an offset from N: -1 before N."""
    numbers = tuple(int(n) for n in re.findall(r"\d+", version)[:3])
    if numbers <= LAST_BEFORE_N:
        return -1
    return sum(1 for later in AFTER_N if numbers >= later)


def flagged(
    statements: Iterable[Mapping[str, Any]], keepermap: set[str], refresh: frozenset[str]
) -> set[str]:
    """The targets of a request's statements: rows of `system.query_log` with
    `query_kind`, `tables`, `settings`, `log_comment` and `query`. `keepermap` holds
    the KeeperMap tables as `loom.<name>`; a statement whose shape is in `refresh` is a
    registry's refresh read."""
    out: set[str] = set()
    unnamed = False
    for s in statements:
        query = str(s["query"])
        if statement_shape(query) in refresh:
            continue
        for table in sorted(set(s["tables"]) & keepermap):
            if table != LEASES:
                out.add(f"keeper:{table.removeprefix('loom.')}")
            elif lease := _LEASE.search(query):
                out.add(f"keeper:{lease.group(1)}")
            else:
                # An insert sends its names as data: the request's other statements
                # on the lease name them.
                unnamed = True
        if s["query_kind"] != "Select":
            continue
        if str(dict(s["settings"]).get("select_sequential_consistency", "0")) == "1":
            found = _SITE.search(str(s["log_comment"]))
            site = found.group(1) if found else "?"
            out.update(
                f"seq:{t.removeprefix('loom.')}@{site}"
                for t in s["tables"]
                if t.startswith("loom.") and t not in keepermap
            )
        else:
            out.update(f"final:{t}" for t in _FINAL.findall(query))
    if unnamed and not any(t.startswith("keeper:") and t[-1] in "/:" for t in out):
        out.add(f"keeper:{LEASES.removeprefix('loom.')}")
    return out


def problems(
    op: str,
    sent: set[str],
    build: int,
    allowed: Iterable[Allowed] = P_ALLOWED,
    kept: Iterable[Kept] = P_KEPT,
) -> list[str]:
    """Why `op`'s targets `sent`, over every request the test sent, break the rules for
    a build at offset `build` from N; none when they keep them."""
    allowed = [e for e in allowed if op in e.ops]
    kept = [e for e in kept if op in e.ops]
    named = {e.target for e in (*allowed, *kept)}
    out = [f"unlisted: {op} sends {t}" for t in sorted(sent - named)]
    out += [
        f"stale: {op} sent {e.target} in no request; delete its entry"
        for e in (*allowed, *kept)
        if e.target not in sent
    ]
    out += [
        f"expired: {op} still sends {e.target}, due off the path in {e.release} ({e.item})"
        for e in allowed
        if release_offset(e.release) <= build
    ]
    if any(t.endswith("@?") for t in sent):
        out.append(
            "a sequential read names no site: start the server with "
            "LOOM_CH_LOG_COMMENT_SEQ_SITE=true"
        )
    return out
