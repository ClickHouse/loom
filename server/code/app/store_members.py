"""A store member's chunk reads, while this process cannot name its code store.

A multi-branch repository's branches share their chunks in one code store (a namespace
named `crs-<24 hex>`, reserved by `server.core.naming`), and each member's own rows hold
none. `loom.code_repos.store_member` marks such a member. A build that cannot read stores
would find no chunk under the member's name, so it answers a chunk read of one with
INDEXING, which says "retry later", and never with an empty result, which says "no
match". The members are de-shared, or the build that reads stores returns, and the
answer changes. Graph, manifest, state, ledger and PR reads are a member's own rows, so
they answer as for any namespace.

This build reads stores: a flagged member reads through its store as soon as the
multi-branch registry this process read names that store. Until then (the flag reached
this process before the membership did, or the membership moved to content of its own
before the flag was cleared) its chunk reads answer INDEXING as on a build that reads
none. A deployment where an older build still serves never holds a shared-only member:
the first store is created only once every live process reads stores
(`store_fleet`, `fleet_at`).

A chunk read is an op in `CHUNK_READ_OPS`, and every namespace it reads is checked, wherever
the namespace came from: the gate checks the one the request names
(`server.transport.gates.authorize`, after the caller is admitted, so a caller the gate
refuses learns nothing about the namespace); the fan-out checks every entry of a
`namespaces` list and every namespace Loom adds on its own, such as a release branch or a
trunk (`server.code.app.search_fanout`). The check reads the configuration every code read
already does (`configured_repos`), which refuses until the registry has been read.

Only a registry row carries the flag; an operator entry never does (`set_store_member_flag`
writes nothing for it). An operator entry a branch was added to is a member through the
store registry alone, so a build that cannot read stores has no flag to refuse its chunk
reads by.

A new branch whose first publication is not complete is no business of this module:
`transport.gates.refuse_unpublished` is the one gate for a namespace that holds rows not yet
published, a plain member included (`common.seeding`).
"""

from __future__ import annotations

from collections.abc import Iterable

from server.code.domain.index.repos import repo_for_namespace
from server.core.errors import IndexingError

# The `code.*` ops whose answer is read from the chunks of the namespaces they read: the
# content, the ranking over it, or a verdict on whether some text is in it.
CHUNK_READ_OPS: frozenset[str] = frozenset(
    {
        "code.ask",
        "code.backport_gap",  # whether a fix's patch is on each release branch
        "code.branch.diff",  # the definitions of both sides are compared by their chunks' hashes
        "code.calibrate",  # the probes are the namespace's documented units, read from its chunks
        "code.context_pack",  # a task pack runs code.search
        "code.conventions",
        "code.coverage_claim",  # the positive control greps the tests
        "code.edit_context",
        "code.enclosing",
        "code.examples",
        "code.grep",
        "code.outline",
        "code.search",
        "code.setting_facts",
        "code.symbol",
        "code.test_home",  # the paths that contain a test's name
        "code.verify",
        "code.verify_citations",
    }
)

# The `code.*` ops that read no chunk: the registry and its administration, index state and
# its work queue, the graph, the PR and review ledger, git history, coverage runs and files.
# A new op goes in one of the two sets; tests/unit/test_store_member_reads.py fails until it
# does.
NO_CHUNK_READ_OPS: frozenset[str] = frozenset(
    {
        "code.agent_sessions",
        "code.agent_use",
        "code.backport_gaps",
        "code.bisect_candidates",
        "code.blame_range",
        "code.catch_up",
        "code.callees",
        "code.callers",
        "code.changed_paths",
        "code.context_packs",
        "code.coverage",
        "code.coverage.unwatch",
        "code.coverage.watch",
        "code.diagram",
        "code.draft_doc",
        "code.draft_targets",
        "code.files",
        "code.first_build",
        "code.history",
        "code.hook_events",
        "code.impact",
        "code.index_errors",
        "code.index_status",
        "code.map",
        "code.outcome",
        "code.path_guards",
        "code.pr_check",
        "code.rename_plan",
        "code.repo.remove_all",
        "code.why",
        "code.read",
        "code.recent_commits",
        "code.refresh",
        "code.reindex",
        "code.repo.add",
        "code.repo.add_branch",
        "code.repo.pin",
        "code.repo.remote_branches",
        "code.repo.remove",
        "code.repo.set_access",
        "code.repo.set_documents",
        "code.repo.set_pr_decisions",
        "code.repo.set_source",
        "code.repo_group.delete",
        "code.repo_group.list",
        "code.repo_group.set",
        "code.repos",
        "code.review_brief",
        "code.scip_ingest",
        "code.scip_status",
        "code.session_timeline",
        "code.symbol_history",
        "code.test_gate",
        "code.tests_for",
        "code.trace",
    }
)


def reads_chunks(op_name: str) -> bool:
    """Whether the op named reads chunks of the namespaces it reads."""
    return op_name in CHUNK_READ_OPS


def is_store_member(org: str, namespace: str) -> bool:
    """Whether the registry marks (org, namespace) as a code store's member. RegistryUnread
    until the registry has been read: a flag not yet known is not read as absent."""
    cfg = repo_for_namespace(org, namespace)
    return cfg is not None and cfg.store_member


def store_unknown(org: str, namespace: str) -> bool:
    """Whether this process cannot name the store a flagged member reads through: the
    multi-branch registry it read does not hold the namespace as a store's member (a
    flag that landed before the membership reached this snapshot, or a membership
    switched to content of its own before the flag was cleared). A pinned member is
    known: it reads rows of its own whatever its flag says here, which is what a process
    sees between a pin and its next registry read. RegistryUnread until that registry
    is read."""
    from server.code.domain.index import stores

    m = stores.member(org, namespace)
    return m is None or not (m.pinned or m.store)


def refuse_store_member_read(op_name: str, org: str, namespace: str) -> None:
    """Raise INDEXING when `op_name` reads chunks of a namespace the registry flags as a
    store member and this process cannot name its store. A member whose store this
    process knows reads through it (`content_store`)."""
    if (
        namespace
        and reads_chunks(op_name)
        and is_store_member(org, namespace)
        and store_unknown(org, namespace)
    ):
        raise IndexingError(
            f"{namespace} shares its chunks with other branches of its repository through a "
            "code store, which this build cannot read; retry once the build that reads it "
            "returns or the branch is given its own content",
            retry_after_s=60,
        )


def refuse_store_member_reads(op_name: str, org: str, namespaces: Iterable[str]) -> None:
    """`refuse_store_member_read` for every namespace an op reads beside the one the gate
    checked: a `namespaces` list, or one Loom added on its own."""
    if reads_chunks(op_name):
        for ns in namespaces:
            refuse_store_member_read(op_name, org, ns)
