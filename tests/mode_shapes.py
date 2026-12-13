"""What a Postgres-mode request may send to ClickHouse, as data the statement-shape test
checks (`tests/integration/test_write_statement_shapes.py`).

A Postgres-mode request path sends no KeeperMap statement, no FINAL point read and no
ClickHouse-only step (docs/architecture/storage-authority.md, "No impact between
modes"). Each statement of a request that could be one is *flagged* with a target:

- `keeper:<table>`: a statement on a KeeperMap table; one on the lease table is
  `keeper:<prefix>` by the names its `name` predicate or wave insert holds, cut after
  their first `/` or `:` (`flagged` says how an insert that sends its names as data is
  flagged);
- `final:<table>`: a SELECT that reads the table with FINAL;
- `seq:<table>@<site>`: each table a sequentially consistent read reads, with the code
  that asked for the read (the server's `LOOM_CH_LOG_COMMENT_SEQ_SITE` writes it into
  `log_comment`). A sequential FINAL read is flagged this way alone.

Every flagged target of an op must match an entry for that op: `P_ALLOWED` names the
change that takes the statement off the path and the release it lands in, `P_KEPT` a
statement the property keeps for good, and why. Over every request the test sent for an
op (`problems`):

- *unlisted*: a target no entry of the op names fails;
- *stale*: an entry whose target the op sent in no request fails, so the change that
  takes a statement off the path deletes its entry; an entry marked
  `in_every_request=False` is never stale: a read a process caches, sent only by the
  request that finds the cache cold, or a step only some writes reach;
- *expired*: a `P_ALLOWED` entry whose release the build has reached fails.

Releases are offsets from release N, the first after v1.4.2.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from server.core.ch_statement_text import statement_shape
from server.core.leases import LOCK_TABLE

# The releases cut since the last one before N, oldest first: append each release's
# version once it is cut. A build above k + 1 of them is at N+k.
CUT: tuple[tuple[int, int, int], ...] = ((1, 4, 2),)


@dataclass(frozen=True)
class Allowed:
    """A flagged target the ops may send until `release`, when `item` has removed it."""

    ops: tuple[str, ...]
    target: str
    item: str
    release: str
    in_every_request: bool = True


@dataclass(frozen=True)
class Kept:
    """A flagged target the property keeps on the ops' path, for `reason`."""

    ops: tuple[str, ...]
    target: str
    reason: str
    in_every_request: bool = True


def _seq(site: str, *tables: str) -> list[str]:
    return [f"seq:{t}@{site}" for t in tables]


def _allowed(
    ops: tuple[str, ...], targets: list[str], item: tuple[str, str], *, every: bool = True
) -> list[Allowed]:
    return [Allowed(ops, t, *item, in_every_request=every) for t in targets]


def _kept(
    ops: tuple[str, ...], targets: list[str], reason: str, *, every: bool = True
) -> list[Kept]:
    return [Kept(ops, t, reason, in_every_request=every) for t in targets]


# The ops of an entry for a read a process caches for an org, a namespace or an agent:
# whichever request first finds the cache cold sends it, whatever its op.
ANY = ("*",)


def _for(entry: Allowed | Kept, op: str) -> bool:
    return op in entry.ops or entry.ops == ANY


_SET = ("memory.set", "memory.set.if_match", "memory.pin")
# A proposal skips the review policy and the suite holds, and checks its citations.
_PROPOSED = "memory.set.proposed"
_UPDATE = ("memory.update", "memory.update_by_id")
_REDACT = ("memory.redact", "memory.redact.promoted")
_USER_ERASURE = "erasure.request.user_id"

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
_ERASE = "an erasure's ClickHouse steps: the user's rows ClickHouse holds in both modes"

P_ALLOWED: tuple[Allowed, ...] = (
    *_allowed(("memory.set", _PROPOSED), ["keeper:graph_projections"], _GRAPH_MARKS),
    *_allowed(
        ("memory.set.if_match", "memory.pin", "memory.delete_version"),
        ["keeper:memory_key/"],
        _KEY_LEASES,
    ),
    *_allowed(("memory.delete",), ["keeper:memory_refusal/"], _PUBLICATION_FENCES),
    *_allowed(
        ("memory.promote", "memory.demote", _USER_ERASURE),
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
            *_seq("memory.app.bulk_set._bulk_namespace_row", "namespaces"),
            *_seq("memory.app.bulk_set._bulk_phases", "namespace_types"),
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
        ("knowledge.add",), _seq("knowledge.app.document_gate.admit", "knowledge_suites"), _SUITES
    ),
    *_allowed(
        ("knowledge.restore",), _seq("knowledge.app.restore._restore", "knowledge_suites"), _SUITES
    ),
    *_allowed((*_SET, _PROPOSED, *_UPDATE), ["final:conflict_allowlist"], _HEADS),
    *_allowed(("knowledge.add", "knowledge.search"), ["final:documents"], _HEADS),
    *_allowed(
        ("memory.demote",), ["final:shared", *_seq("memory.app.promote._demote", "shared")], _HEADS
    ),
    *_allowed((*_SET, _PROPOSED, *_UPDATE), ["final:entity_canonical_map"], _ENTITY_MAP),
    *_allowed(
        ("knowledge.restore",),
        _seq("knowledge.app.restore._restore", "erasure_requests"),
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
    # What a user erasure reads and claims of the user's grants, identity and documents.
    *_allowed(
        (_USER_ERASURE,),
        [
            "keeper:account:",
            "keeper:collections:",
            *_seq("auth.grant_claims._bounded", "collections", "namespaces"),
            *_seq("identity.store.grants.live_rows_of", "namespace_grants"),
            *_seq("identity.store.grants.rows_granted_by", "namespace_grants"),
        ],
        _GRANTS,
    ),
    *_allowed(
        (_USER_ERASURE,),
        [
            "final:collections",
            "final:principal_groups",
            *_seq("auth.aliases.spellings", "namespaces"),
            *_seq("identity.store.invites.made_by", "namespace_invites"),
        ],
        _SETTINGS,
    ),
    *_allowed(
        (_USER_ERASURE,),
        [
            "final:documents",
            "final:shared",
            *_seq("erasure.store.steps_memory.erase_blobs_by_user", "documents"),
            *_seq("erasure.store.steps_pg.documents_in_clickhouse", "documents"),
        ],
        _HEADS,
    ),
    # Reads a process caches: namespace kinds, retention stamps, capture consent, a
    # caller's aliases, and the blacklist the watermark found moved.
    *_allowed(
        ANY,
        [
            *_seq("identity.app.namespace_kinds._read", "namespaces"),
            *_seq("identity.app.retention_stamp._read", "namespaces", "org_retention"),
            "final:namespaces",
            "final:sso_links",
        ],
        _SETTINGS,
        every=False,
    ),
    *_allowed(
        ANY,
        _seq("memory.app.blacklist_guard._refresh_cache", "blacklist_version"),
        _BRANCHES,
        every=False,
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
    # A set of a stored key, one whose text is near another row's, and one whose edges
    # land after a later write moved its key on: the setups of other cases send them, the
    # new keys of `memory.set`'s own never.
    *_kept(
        ("memory.set",),
        [
            *_seq("memory.app.set_commit._pg_peer_rows", "memory"),
            *_seq(
                "memory.app.triple_projections.linked_triples",
                "entity_triple_rows",
                "entity_triples",
            ),
            *_seq(
                "memory.app.projections._end_edges_slice",
                "_migrations",
                "entity_edge_memories",
                "entity_edge_rows",
                "entity_edges",
                "memory",
                "memory_versions",
            ),
            *_seq("memory.app.edge_repair.value_ended_at", "memory_versions"),
            *_seq("memory.app.edge_repair._end_edges_of", "entity_edge_rows"),
        ],
        _CH_ROWS,
        every=False,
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
        ("memory.get",),
        _seq("memory.app.handlers.handle_memory_get", "memory_instruction_refs"),
        _CH_ROWS,
    ),
    *_kept(
        ("memory.list",),
        _seq("memory.app.query.handle_memory_list", "memory_instruction_refs"),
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
            "entity_summaries",
            "memory",
            "memory_belief_sources",
            "memory_chunks",
            "memory_code_links",
            "memory_embeddings",
            "memory_extraction_queue",
            "memory_reinforcement",
            "session_summaries",
            "shared",
        ),
        _BARRIER,
    ),
    # The census, the refusal capture and the steps of a user erasure, and the leases
    # that fence the writers of the ledgers it rewrites.
    *_kept(
        (_USER_ERASURE,),
        [
            *[
                f"final:{t}"
                for t in (
                    "code_index_state",
                    "context_blobs",
                    "conversation_embeddings",
                    "conversation_threads",
                    "entity_edge_memories",
                    "entity_summaries",
                    "entity_triple_memories",
                    "entity_vectors",
                    "memory_belief_sources",
                    "memory_chunk_sources",
                    "memory_chunks",
                    "memory_code_links",
                    "memory_event_refs",
                    "memory_evidence",
                    "memory_extraction_queue",
                    "memory_record_conflicts",
                    "memory_record_fields",
                    "memory_records",
                    "session_summaries",
                    "tasks",
                    "working_memory",
                )
            ],
            *[
                f"keeper:{name}"
                for name in (
                    "_migration_lock",
                    "agent_run_claims",
                    "budget.warning.writer/",
                    "code_links/",
                    "corrections.writer/",
                    "knowledge_reports.writer/",
                    "schema_checks.writer/",
                )
            ],
            *_seq(
                "core.vectors.index.state.fill_wait_seconds",
                "chunk_vector_state",
                "memory_vector_state",
            ),
            *_seq(
                "core.vectors.index.state.pending_drops",
                "chunk_vector_state",
                "memory_vector_state",
            ),
            *_seq("erasure.store.steps_memory.chunk_terms_fill_wait_seconds", "chunk_vector_state"),
            *_seq(
                "erasure.store.census.table_residue",
                "corrections",
                "instance_transfer_orgs",
                "knowledge_reports",
                "knowledge_schema_checks",
                "learnings_queue",
                "learnings_supporters",
            ),
            *_seq(
                "erasure.store.refusals._record_sources",
                "entity_summaries",
                "memory",
                "memory_chunks",
                "memory_embeddings",
                "memory_evidence",
                "memory_extraction_queue",
                "memory_versions",
                "session_summaries",
            ),
            *_seq(
                "erasure.store.refusals._capture_native_dependents",
                "memory_chunks",
                "memory_embeddings",
            ),
            *_seq(
                "erasure.store.steps_graph.delete_code_answers_by_user",
                "code_answers",
                "memory",
                "memory_versions",
            ),
            *_seq("erasure.store.steps_ledgers.delete_corrections_by_user", "corrections"),
            *_seq(
                "erasure.store.steps_ledgers.delete_knowledge_reports_by_user", "knowledge_reports"
            ),
            *_seq(
                "erasure.store.steps_ledgers.delete_learnings_queue_by_user",
                "knowledge_reports",
                "learnings_queue",
                "learnings_supporters",
            ),
            *_seq("erasure.store.steps_ledgers.drop_instance_transfers", "instance_transfer_orgs"),
            *_seq(
                "erasure.store.steps_ledgers.scrub_schema_checks_by_user", "knowledge_schema_checks"
            ),
            *_seq("erasure.store.steps_ledgers.usage_label_namespaces", "memory_usage_events"),
            *_seq("erasure.store.steps_memory._delete_user_spend", "agent_spend_hourly"),
            *_seq(
                "erasure.store.steps_memory.erase_blobs_by_user",
                "blob_uploads",
                "knowledge_ingestions",
                "knowledge_uploads",
            ),
        ],
        _ERASE,
    ),
    # Scans a process caches: the agent's mentor profile, a namespace's search
    # calibration, an org's chunk vector state.
    *_kept(
        ANY,
        [
            "final:agent_runs",
            "final:chunk_vector_state",
            "final:memory",
            "final:memory_embeddings",
            "final:namespace_calibration_result",
        ],
        _SCAN,
        every=False,
    ),
)

_FINAL = re.compile(r"\bloom\.(\w+)(?:\s+AS\s+\w+)?\s+FINAL\b", re.IGNORECASE)
# The lease names a statement on the lease table addresses: its `name = '...'` or
# `name IN [...]` predicate, or the array a wave insert takes its names from.
_LEASE_NAMES = re.compile(
    r"\bname\s*=\s*'([^']*)'|(?:\bname\s+IN\s+|\barrayJoin\()(?:_CAST\()?\[([^\]]*)\]",
    re.IGNORECASE,
)
_QUOTED = re.compile(r"'([^']*)'")
_SITE = re.compile(r"\bseq@(\S+)")


def release_offset(release: str) -> int:
    """`N` -> 0, `N+2` -> 2: a release as an offset from N."""
    base, _, plus = release.partition("+")
    if base != "N":
        raise ValueError(f"a release is N or N+<k>, not {release!r}")
    return int(plus or 0)


def build_offset(version: str) -> int:
    """The build's release as an offset from N: -1 before N."""
    numbers = tuple(int(n) for n in re.findall(r"\d+", version)[:3])
    return sum(1 for cut in CUT if cut < numbers) - 1


def _lease_prefixes(query: str) -> set[str]:
    """The prefixes of the lease names in `query`, each cut after its first `/` or `:`."""
    names: list[str] = []
    for found in _LEASE_NAMES.finditer(query):
        names += [found[1]] if found[1] is not None else _QUOTED.findall(found[2])
    return {re.split(r"(?<=[/:])", name, maxsplit=1)[0] for name in names}


def flagged(
    statements: Iterable[Mapping[str, Any]], keepermap: set[str], refresh: frozenset[str]
) -> set[str]:
    """The targets of a request's statements: rows of `system.query_log` with
    `query_kind`, `tables`, `settings`, `log_comment` and `query`. `keepermap` holds
    the KeeperMap tables as `loom.<name>`; a statement whose shape is in `refresh` is a
    registry's refresh read.

    A lease insert that sends its names as data names none: it is flagged
    `keeper:_migration_lock` unless the request's other lease statements name exactly
    one prefix, which is then its own."""
    out: set[str] = set()
    prefixes: set[str] = set()
    unnamed = False
    for s in statements:
        query = str(s["query"])
        if statement_shape(query) in refresh:
            continue
        for table in sorted(set(s["tables"]) & keepermap):
            if table != LOCK_TABLE:
                out.add(f"keeper:{table.removeprefix('loom.')}")
            elif named := _lease_prefixes(query):
                prefixes |= named
            else:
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
    out.update(f"keeper:{p}" for p in prefixes)
    if unnamed and len(prefixes) != 1:
        out.add(f"keeper:{LOCK_TABLE.removeprefix('loom.')}")
    return out


def unlisted(
    op: str,
    sent: set[str],
    allowed: Iterable[Allowed] = P_ALLOWED,
    kept: Iterable[Kept] = P_KEPT,
) -> list[str]:
    """The targets of `op` in `sent` no entry for `op` names."""
    entries: list[Allowed | Kept] = [*allowed, *kept]
    named = {e.target for e in entries if _for(e, op)}
    return [f"unlisted: {op} sends {t}" for t in sorted(sent - named)]


def problems(
    op: str,
    sent: set[str],
    build: int,
    allowed: Iterable[Allowed] = P_ALLOWED,
    kept: Iterable[Kept] = P_KEPT,
) -> list[str]:
    """Why `op`'s targets `sent`, over every request the test sent for it, break the
    rules for a build at offset `build` from N; none when they keep them."""
    own_allowed = [e for e in allowed if _for(e, op)]
    own_kept = [e for e in kept if _for(e, op)]
    out = unlisted(op, sent, own_allowed, own_kept)
    entries: list[Allowed | Kept] = [*own_allowed, *own_kept]
    out += [
        f"stale: {op} sent {e.target} in no request; delete its entry"
        for e in entries
        if e.in_every_request and e.target not in sent
    ]
    out += [
        f"expired: the entry for {op} and {e.target} was due off the path in {e.release} "
        f"({e.item}); take the statement off the path and delete the entry"
        for e in own_allowed
        if release_offset(e.release) <= build
    ]
    if any(t.endswith("@?") for t in sent):
        out.append(
            "a sequential read names no site: the server runs without "
            "LOOM_CH_LOG_COMMENT_SEQ_SITE=true, or the read set the setting without "
            "statement_settings"
        )
    return out
