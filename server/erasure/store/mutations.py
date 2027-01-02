"""How an erasure step changes rows: count, then an ALTER UPDATE/DELETE (or a
lightweight DELETE) awaited through system.mutations by its own tag, on every replica.

The count and the mutation share one filter, so the count can never report
rows the mutation didn't touch.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from server.core import replicas
from server.core.ch import (
    class_timeout_s,
    marked_mutations,
    mutate_org,
    statement_timeout,
    write_limit_s,
)
from server.core.ch_errors import MEMORY_LIMIT_EXCEEDED_CODE, error_code, no_answer
from server.core.ch_names import split_table
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.core.errors import BackendUnavailableError
from server.core.hashing import sha256_text
from server.core.repo_base import _CHClient, _default_client
from server.erasure.domain.held_scope import DocFilter, Kind
from server.erasure.store.predicates import (
    MIRROR_NS_EQ,
    MIRROR_NS_IN,
    NS_EQ,
    NS_IN,
    READ_NS_HAS,
    READ_NS_HAS_ANY,
    SHADOW_CLUSTERS_EQ,
    SHADOW_CLUSTERS_IN,
    WINDOW_NS_HAS,
    WINDOW_NS_HAS_ANY,
)
from server.erasure.store.rows import MutationRow
from server.settings import settings

log = logging.getLogger(__name__)


def _now_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# A mutation is awaited by state, not by socket. With `mutations_sync = 2`
# the ALTER's HTTP response waits for the rewrite, and one UPDATE over 200
# namespaces of memory_embeddings can outlive the client's 300 s read
# timeout while ClickHouse keeps mutating. So the ALTER returns at once and
# the step polls system.mutations for its own command, found by a tautology
# carrying a per-submission tag — `('erasure:<hex>' = 'erasure:<hex>')`
# survives into system.mutations.command verbatim. A self-hosted ReplicatedMergeTree
# replica lists its own progress on the command, so every read asks every replica
# (`replicas.read`) and the command is done once each of them lists it done: the replica
# the step reached can be done while another still serves the rows to a read it reaches.
# On SharedMergeTree every replica lists the one shared command.
_MUTATION_TAG_PARAM = "erasure_mutation_tag"
_MUTATION_POLL_S = 1.0
_MUTATION_POLL_SLOW_S = 5.0
_MUTATION_POLL_SLOW_AFTER_S = 30.0
# A submitted mutation that never shows up: the table keeps only the last
# `finished_mutations_to_keep` finished commands, so a tiny mutation that
# completed and was evicted between submit and first poll looks the same as
# one that was never registered. Past the grace the residue census is the
# arbiter, as it is for every other step.
_MUTATION_FIRST_SEEN_GRACE_S = 15.0
_MUTATION_FAIL_POLLS = 3
# Polls that report any failure this long in a row fail the step, under the 60 s floor of
# a worker's pass deadline, so `erasure_recovery` counts the attempt and resumes the next
# saga in the same pass.
# not a setting: past the recovery pass deadline, one such mutation stalls every resume
_MUTATION_FAIL_WAIT_S = 45.0


class MutationFailed(RuntimeError):
    """ClickHouse reports `latest_fail_reason` on the saga's mutation and keeps
    retrying it; the saga fails with the reason instead of waiting forever."""


class MutationStillRunning(TimeoutError):
    """The saga's mutation was still running when the wait budget ran out."""


class ReplicaUnreachable(BackendUnavailableError):
    """A replica did not answer an erasure's read of every replica: no connection try
    reached it, or the connection to it broke or timed out (`ch_errors.no_answer`). An
    outage, so the saga gives the attempt back (`saga._gives_back_attempt`) and the
    recovery worker runs it again once the replica answers. So does an erasure's
    partition drop that an inactive replica leaves unfinished (UNFINISHED: the drop
    waits for no inactive replica, `steps_index_vectors.EVERY_REPLICA`). A replica that
    answers with a refusal, such as one whose remote user lacks the grant (497), is no
    outage, and its attempt counts. So does a replica that accepts the read and then
    hangs: the read reaches its own deadline first (`BackendTimeoutError`, or 159 from
    `max_execution_time`), which a costly read reaches as well."""


class WaitCut(BackendUnavailableError):
    """A wait for a mutation reached the end of the work that runs it (`cut_at`: a worker
    pass's deadline, or a share of the pass) before its own limit, with the command still
    pending: the work ran out, not the wait, so the saga gives the attempt back
    (`saga._gives_back_attempt`) and a later pass waits again."""


async def replica_rows(
    ch: _CHClient, cluster: str, sql: str, params: dict[str, Any], **kw: Any
) -> list[dict[str, Any]]:
    """The rows of `sql`, a read of every server of `cluster` ('' for the connected one
    alone), sent with `kw`: `ReplicaUnreachable` when a server of the cluster did not
    answer."""
    try:
        return await ch.query_all(sql, params=params, **kw)
    except Exception as e:
        if cluster and no_answer(e):
            raise ReplicaUnreachable(
                "a ClickHouse replica did not answer the read of every replica"
            ) from e
        raise


class MutationsAhead(BackendUnavailableError):
    """A step's rows still wait for mutations on their table once the step's wait for them
    ran out: its own, or another writer's, behind which it sends none of its own. The
    attempt counts, as for a mutation of the saga's own that outlasts its wait
    (`MutationStillRunning`): where the wait ends at its own limit, as outside a worker
    pass, one that keeps failing, or traffic that never leaves the table idle, ends the
    saga abandoned for a person to see. In the recovery worker the pass's cut (`cut_at`)
    ends the wait first at the default limit, with `WaitCut`, which gives the attempt
    back: the saga stays `failed` under `LoomErasureBehind` and runs again at each pass."""


# When each wait for a mutation inside `cut_at` ends at the latest (monotonic).
_CUT_AT: contextvars.ContextVar[float] = contextvars.ContextVar(
    "loom_erasure_wait_cut", default=float("inf")
)


@contextlib.contextmanager
def cut_at(at: float) -> Iterator[None]:
    """End each wait for a mutation inside the block at `at` (monotonic), or at an
    enclosing block's earlier end: a wait whose command is still pending there, before its
    own limit, raises `WaitCut` after one last poll. Its own limit running out first raises
    `MutationStillRunning`, which counts the attempt."""
    token = _CUT_AT.set(min(_CUT_AT.get(), at))
    try:
        yield
    finally:
        _CUT_AT.reset(token)


def cut_left() -> float:
    """Seconds until the enclosing `cut_at` ends the waits inside it; infinite outside
    one."""
    return _CUT_AT.get() - time.monotonic()


# The saga whose steps are running, for the mutation tag. With the saga id in
# the tag, a step that is re-run — by the recovery worker after a crash, or by
# the CLI after the harness killed it — finds its own still-pending mutation
# in system.mutations and waits for it instead of submitting another.
_SAGA_ID: contextvars.ContextVar[str] = contextvars.ContextVar("loom_erasure_saga_id", default="")
_STEP: contextvars.ContextVar[str] = contextvars.ContextVar("loom_erasure_step", default="")
# The step names of a release runner (`hold_waits`): they tag its mutations only. The saga
# they finish has completed, so no ledger records them as its steps.
RELEASE_STEP_PREFIX = "release:"


@contextlib.contextmanager
def saga_scope(erasure_id: str) -> Iterator[None]:
    """Name every mutation submitted inside the block after the saga `erasure_id`: the
    tags of this module's statements, and the saga's prefix on every other mutation of
    rows the block sends (`marked_mutations`), which `wait_for_saga_done` finds."""
    token = _SAGA_ID.set(str(erasure_id or ""))
    try:
        with marked_mutations(_saga_tags()):
            yield
    finally:
        _SAGA_ID.reset(token)


def current_saga() -> tuple[str, str]:
    """The saga id and step the running statement belongs to ("" outside one)."""
    return _SAGA_ID.get(), _STEP.get()


@contextlib.contextmanager
def step_scope(step: str) -> Iterator[None]:
    """Name the saga step every mutation inside the block belongs to (its tag)."""
    token = _STEP.set(step)
    try:
        yield
    finally:
        _STEP.reset(token)


# When the erasure being run or counted was recorded. Work that began before it may still
# write what the erasure deletes, and work after it is not the erasure's to delete: a user
# keeps making calls after asking to be erased, so a table that takes a row on each of
# them (`loom.read_receipts`) is counted up to this time.
_RECORDED: contextvars.ContextVar[datetime | None] = contextvars.ContextVar(
    "loom_erasure_recorded", default=None
)


@contextlib.contextmanager
def recorded_scope(at: datetime) -> Iterator[None]:
    """Inside the block, `recorded()` is the second of `at`: when the erasure was recorded."""
    token = _RECORDED.set(as_aware_utc(at))
    try:
        yield
    finally:
        _RECORDED.reset(token)


def recorded() -> datetime:
    """The second the erasure being run or counted was recorded in, as its ledger row
    holds it, so its first run and a resume read one value (the current second outside
    one)."""
    return (_RECORDED.get() or _now_naive().replace(tzinfo=UTC)).replace(microsecond=0)


def recorded_before() -> datetime:
    """The end of the second `recorded()` names: a Postgres count of the rows stamped up to
    that second takes those before it."""
    return recorded() + timedelta(seconds=1)


def recorded_at() -> datetime:
    """`recorded()` as naive UTC, as a `DateTime` column compares."""
    return to_naive_utc(recorded())


# When the completed erasure a reconcile runs again completed. An erasure covers what its
# user wrote by its completion: a step that would rewrite what the same user wrote in a
# later second leaves it. A saga names none.
_COMPLETED: contextvars.ContextVar[datetime | None] = contextvars.ContextVar(
    "loom_erasure_completed", default=None
)


@contextlib.contextmanager
def completed_scope(at: datetime) -> Iterator[None]:
    """Inside the block, `completed()` is the second of `at`: when the erasure a replay
    runs again completed, as its ledger row holds it."""
    token = _COMPLETED.set(as_aware_utc(at).replace(microsecond=0))
    try:
        yield
    finally:
        _COMPLETED.reset(token)


def completed() -> datetime | None:
    """The second the erasure a replay runs again completed in; None in a saga, whose
    steps bound nothing by it."""
    return _COMPLETED.get()


def count_deadline(scope_type: str) -> contextlib.AbstractContextManager[None]:
    """The deadline one table's count runs under. Few sort keys order a user's rows, so a
    user-scope count can read every row the org has in a table, and `loom.read_receipts`
    has one for each item a read served: it takes the DDL class's deadline, as a step's
    delete does, where the read deadline would fail the census of a large org. With
    `ch_timeout_ddl_s` 0 the scope sets nothing and the read deadline stands. A
    namespace's or a session's count keeps the read deadline: it reads the granules of
    its key range."""
    if scope_type in ("namespace", "session"):
        return contextlib.nullcontext()
    return statement_timeout(class_timeout_s("ddl"))


# The document tables an erasure's document steps change, by how a legal hold's filter
# names their rows (server/erasure/domain/held_scope.py). Every census table with a
# `source_uri` or `owner_uri` column is here or in DOC_FILTER_EXEMPT
# (tests/unit/test_doc_filter_coverage.py).
DOC_FILTER_KINDS: dict[str, Kind] = {
    "loom.documents": "doc",
    "loom.chunks": "doc",
    # The document index's graph tables, each holding copies of `chunks` rows.
    "loom.chunk_vectors": "doc",
    "loom.chunk_vectors_2": "doc",
    "loom.chunk_vectors_3": "doc",
    "loom.chunk_vectors_4": "doc",
    # The staging table a build of that index fills: the same copies, and a held
    # document's rows the build refilled after the drop are no residue there either.
    "loom.chunk_vectors_staging": "doc",
    "loom.chunk_ivf": "doc",
    "loom.document_parses": "doc",
    "loom.document_anchors": "doc",
    "loom.document_open_marks": "doc",
    "loom.document_marks": "doc",
    "loom.document_mark_events": "doc",
    # A link row belongs to the page that declares it: a held page of the scope keeps its
    # edges (a namespace erasure still scrubs other namespaces' edges into it).
    "loom.document_links": "doc",
    "loom.document_link_targets": "doc",
    "loom.datasets": "doc",
    "loom.dataset_rows": "doc",
    "loom.knowledge_held_items": "doc",
    # Each document's newest row, as its view copies it: a held document keeps it.
    "loom.document_label_heads": "doc",
    "loom.discussion_turns": "doc",
    # An agent's proposed edit of a document: a held document keeps its drafts too.
    "loom.document_drafts": "doc",
    # A link, end or alias row belongs to the item that asserts it: a held owner keeps its
    # rows, and links other items hold to it stay theirs.
    "loom.item_links": "owner_doc",
    "loom.item_link_ends": "owner_doc",
    "loom.address_aliases": "owner_doc",
    "loom.address_alias_owners": "owner_doc",
    # A link's target check goes with the link: a held owner keeps it.
    "loom.link_target_checks": "owner_doc",
    # An item's facet values and the record of what was derived from it.
    "loom.document_facets": "doc",
    "loom.document_facet_items": "doc",
    "loom.item_derivations": "doc",
    "loom.chunk_terms": "version",
    "loom.document_blobs": "blob",
    "loom.blob_uploads": "blob",
    "loom.knowledge_uploads": "pending",
    "loom.knowledge_ingestions": "pending",
    "loom.knowledge_ingest_cancels": "pending",
}
# Census tables with a `source_uri` or `owner_uri` column the hold filter does not apply
# to, and why.
DOC_FILTER_EXEMPT: dict[str, str] = {
    "loom.decision_sources": (
        "lineage of memory rows, which holds never cover; a decision mined from a held "
        "document follows the cascade's rules"
    ),
    "loom.decision_proposals": (
        "versions of memory rows awaiting review, which holds never cover, as their lineage edges"
    ),
    "loom.link_audit_labels": (
        "audit samples of a source's reference extractor: a sample is no document a hold "
        "keeps, it names its item's addresses and a span of its text, not the text"
    ),
    "loom.label_item_sets": (
        "a label's references to the items its rows were derived from, keyed by mirror, "
        "not by namespace: no document a hold keeps, and a row whose label lost an item "
        "reads for nobody"
    ),
    "loom.decision_strata": (
        "a decision sample's task and item rows: no document a hold keeps, they name an "
        "item's address and revision, and a label's spans and dates, never its text; a "
        "privacy removal deletes them by item namespace and address"
    ),
    "loom.decision_mining": (
        "the mining worker's state of a document: no document a hold keeps, it names an "
        "address, a revision, where its mining stands and decision keys to compare, never "
        "its text; the worker deletes the row of a document it reads as removed"
    ),
}
_DOC_FILTER: contextvars.ContextVar[DocFilter | None] = contextvars.ContextVar(
    "loom_erasure_doc_filter", default=None
)


@contextlib.contextmanager
def doc_filter_scope(f: DocFilter | None) -> Iterator[None]:
    """Inside the block, every document statement carries `f`: it skips the held
    documents (`exclude`, `outside`) or keeps to the filter's own (`include`)."""
    token = _DOC_FILTER.set(f)
    try:
        yield
    finally:
        _DOC_FILTER.reset(token)


def current_doc_filter() -> DocFilter | None:
    return _DOC_FILTER.get()


def doc_filter_sql(table: str, *, sha: str = "toString(sha256)") -> tuple[str, dict[str, Any]]:
    """The fragment (leading ` AND`) and parameters a statement on `table` appends under
    the current filter: ('', {}) outside a scope. A table outside DOC_FILTER_KINDS takes
    nothing under `exclude` and `outside`, where the erasure deletes it as it always has,
    and ` AND 0` under `include`, so a release runner or a batched page changes only the
    filter's document rows."""
    f = _DOC_FILTER.get()
    if f is None:
        return "", {}
    kind = DOC_FILTER_KINDS.get(table)
    if kind is None:
        return (" AND 0", {}) if f.mode == "include" else ("", {})
    return f.predicate(kind, sha=sha)


def mutation_tag(
    table: str, mutation: str, where: str, params: dict[str, Any] | None = None
) -> str:
    """Deterministic within a saga: (saga, step, table, statement, bound values) → one
    tag, so a re-run step finds its own mutation. Two statements of one step differ in
    `mutation`/`where` or in the values bound to them (its slices); two steps may submit
    the same statement, and the step keeps their tags apart. Without a saga in context
    the tag is unique per call."""
    prefix = _saga_tags()
    if not prefix:
        return f"erasure:{uuid.uuid4().hex}"
    bound = json.dumps(params or {}, sort_keys=True, default=str)
    statement = f"{_STEP.get()}\n{table}\n{mutation}\n{where}\n{bound}"
    return f"{prefix}{sha256_text(statement)}"


def step_tag() -> str:
    """The tag a statement the running saga's step sends outside `run_mutation` carries,
    the same on every run of the step, which `find_pending_mutation` and
    `wait_for_saga_mutations` find ("" outside a saga)."""
    prefix = _saga_tags()
    return f"{prefix}{sha256_text(_STEP.get())}" if prefix else ""


def _saga_tags() -> str:
    """What the tag of every mutation of the running saga begins with ("" outside one)."""
    saga = _SAGA_ID.get()
    return f"erasure:{saga}:" if saga else ""


async def replica_cluster(ch: _CHClient) -> str:
    """The cluster whose every server an erasure's read of what each replica holds asks
    (its system.mutations, a table's partitions), '' for the connected server alone
    (`replicas.cluster`)."""
    return await replicas.cluster(ch)


def _mutation_sql(*, pending_only: bool, since: bool = False) -> str:
    """The system.mutations read of every replica for the command carrying a tag, newest
    first, as `replicas.read` fills it in: done once every server lists it done, pending
    while one lists it unfinished or does not list it yet, its parts left summed and a
    failure any of them reports; with `since`, only one created at or after the bound
    `{since:DateTime}`. A server lists a command once."""
    pending = "WHERE is_done = 0 " if pending_only else ""
    after = "AND create_time >= {{since:DateTime}} " if since else ""
    return (
        """
        SELECT mutation_id, done AS is_done, parts_left AS parts_to_do,
               failure AS latest_fail_reason, created AS create_time
        FROM (
            SELECT mutation_id,
                   toUInt8(min(is_done) = 1 AND count() = {servers}) AS done,
                   sum(parts_to_do) AS parts_left,
                   anyIf(latest_fail_reason, latest_fail_reason != '') AS failure,
                   min(create_time) AS created
            FROM {mutations}
            WHERE database = {{db:String}} AND table = {{t:String}}
              """
        + after
        + """AND command LIKE {{pat:String}}
            GROUP BY mutation_id
        )
        """
        + pending
        + """ORDER BY created DESC
        LIMIT 1
        """
    )


def _mutation_read(
    cluster: str,
    table: str,
    tag: str,
    *,
    pending_only: bool,
    since: datetime | None = None,
    skip_unavailable: bool = False,
) -> tuple[str, dict[str, Any]]:
    """The statement and parameters of `_mutation_sql` on the servers of `cluster`, a
    server that does not answer left out with `skip_unavailable`."""
    db, name = split_table(table)
    params: dict[str, Any] = {"db": db, "t": name, "pat": f"%{tag}%"}
    if since is not None:
        params["since"] = to_naive_utc(since).replace(microsecond=0)
    sql = _mutation_sql(pending_only=pending_only, since=since is not None)
    return replicas.read(cluster, sql, params, skip_unavailable=skip_unavailable)


async def latest_mutation(
    table: str, tag: str, *, since: datetime, ch: _CHClient | None = None
) -> MutationRow | None:
    """The newest mutation carrying `tag` on `table` created at or after `since`,
    finished on every replica or not. A command that is the same on every run (a
    MATERIALIZE TTL has no WHERE to carry a tag) is told from an earlier run's by
    `since`. A replica that does not answer is left out of the read, so a worker's pass
    goes on while one is down, and still counts against the command's being done."""
    ch = ch or _default_client()
    cluster = await replica_cluster(ch)
    sql, params = _mutation_read(
        cluster, table, tag, pending_only=False, since=since, skip_unavailable=True
    )
    rows = await ch.query_all(sql, params=params)
    return cast("MutationRow", dict(rows[0])) if rows else None


async def find_pending_mutation(
    table: str, tag: str, *, ch: _CHClient | None = None, cluster: str | None = None
) -> MutationRow | None:
    """The mutation carrying `tag` on `table` that some replica has not finished, if any.
    `cluster`: the servers to ask (`replica_cluster`), read here when None."""
    ch = ch or _default_client()
    if cluster is None:
        cluster = await replica_cluster(ch)
    sql, params = _mutation_read(cluster, table, tag, pending_only=True)
    rows = await replica_rows(ch, cluster, sql, params)
    return cast("MutationRow", dict(rows[0])) if rows else None


async def wait_for_saga_mutations(
    table: str, *, ch: _CHClient | None = None, wait_s: float | None = None
) -> None:
    """Wait until the running saga has no command pending on `table`, under whichever
    step name it was sent; nothing outside a saga or with none pending. For a step whose
    runs name their commands apart, before a run sends its first: no run finds another's
    command by its own tag, so this is how a run waits on the command of the run before
    it, as `_submit_and_wait` does for a tag both runs share. One that keeps failing
    fails the run with its reason (MutationFailed), and one that is slow is not sent
    again behind itself. Every poll reads the pending commands alone: the saga's tags
    also match the commands it finished on the table, and a finished one created in
    the pending command's second may be the newest listed."""
    tags = _saga_tags()
    if tags:
        await wait_for_mutation(table, tags, ch=ch, wait_s=wait_s, pending_only=True)


# The tables where a command the running saga sent, from any step and any statement, is
# not done on every server yet: one lists it unfinished or does not list it.
_SAGA_PENDING_SQL = """
SELECT DISTINCT database, table FROM (
    SELECT database, table
    FROM {mutations}
    WHERE command LIKE {{pat:String}}
    GROUP BY database, table, mutation_id
    HAVING countIf(is_done = 0) > 0 OR count() < {servers}
)
ORDER BY database, table
"""


async def wait_for_saga_done(*, wait_s: float, ch: _CHClient | None = None) -> None:
    """Wait until every replica lists each command the running saga sent done, on every
    table, for up to `wait_s` in all: the barrier before a census, which counts on one
    replica. A step run again after its wait stopped counts on one replica too, which can
    have applied a command another has not, and sends nothing. Past the wait
    `MutationStillRunning`, at the end of an enclosing `cut_at` `WaitCut`, a command that
    keeps failing `MutationFailed`, and a replica that does not answer
    `ReplicaUnreachable`. Nothing outside a saga."""
    tags = _saga_tags()
    if not tags:
        return
    ch = ch or _default_client()
    cluster = await replica_cluster(ch)
    deadline = time.monotonic() + wait_s
    sql, params = replicas.read(cluster, _SAGA_PENDING_SQL, {"pat": f"%{tags}%"})
    for row in await replica_rows(ch, cluster, sql, params):
        await wait_for_mutation(
            f"{row['database']}.{row['table']}",
            tags,
            ch=ch,
            wait_s=max(0.0, deadline - time.monotonic()),
            pending_only=True,
            cluster=cluster,
        )


async def _submit_and_wait(
    table: str,
    *,
    tag: str,
    statement: str,
    params: dict[str, Any],
    ch: _CHClient,
    wait_s: float | None,
) -> MutationRow | None:
    """Submit `statement` (its WHERE already carries the tag tautology) and
    wait for ClickHouse to finish it. Inside a saga the tag is deterministic,
    so a re-run step that finds its mutation still pending waits for it rather
    than submitting a second one. A statement sent inside a saga carries `tag`
    followed by 32 hexadecimal digits drawn for that send, with no separator
    (`scripts/ops/table_rebuild.py` reads the hex after the saga as one run),
    and the wait after the send reads the command that carries them, among
    every command `tag` lists. The probe before a send reads by `tag` alone,
    so it finds a pending command of any send."""
    cluster = await replica_cluster(ch)
    if _SAGA_ID.get():
        pending = await find_pending_mutation(table, tag, ch=ch, cluster=cluster)
        if pending is not None:
            log.info(
                "erasure: step re-run found its mutation %s on %s still pending "
                "(parts_to_do=%s); waiting instead of resubmitting",
                pending.get("mutation_id"),
                table,
                pending.get("parts_to_do"),
            )
            return await wait_for_mutation(table, tag, ch=ch, wait_s=wait_s, cluster=cluster)
        # The digits of this send, after the digest: the wait below reads the command
        # that carries them, among every command the statement's tag lists.
        tag = f"{tag}{uuid.uuid4().hex}"
    await ch.execute(statement, params={**params, _MUTATION_TAG_PARAM: tag})
    return await wait_for_mutation(table, tag, ch=ch, wait_s=wait_s, cluster=cluster)


async def run_mutation(
    table: str,
    *,
    mutation: str,
    where: str,
    params: dict[str, Any],
    stamp: dict[str, Any] | None = None,
    ch: _CHClient | None = None,
    wait_s: float | None = None,
) -> MutationRow | None:
    """`ALTER TABLE {table} {mutation} WHERE {where}`, submitted asynchronously
    and awaited. Returns the final system.mutations row, or None when the
    mutation was never observed (see the grace note above). `stamp` holds the
    values bound beside `params` but kept out of the tag: a re-run stamps a later
    time on the same rows and must still find its own pending mutation."""
    return await _submit_and_wait(
        table,
        tag=mutation_tag(table, mutation, where, params),
        statement=f"""
        ALTER TABLE {table}
        {mutation}
        WHERE ({where})
          AND ({{{_MUTATION_TAG_PARAM}:String}} = {{{_MUTATION_TAG_PARAM}:String}})
        SETTINGS mutations_sync = 0
        """,
        params={**params, **(stamp or {})},
        ch=ch or _default_client(),
        wait_s=wait_s,
    )


async def submit_mutation(
    table: str,
    *,
    orgs: Collection[str] | None,
    mutation: str,
    where: str,
    params: dict[str, Any],
    tag: str,
    ch: _CHClient | None = None,
) -> None:
    """`ALTER TABLE {table} {mutation} WHERE {where}` of the rows of `orgs` (None: any
    org) carrying `tag`, submitted through `mutate_org` and not waited for: the caller looks
    for it by tag at its next pass (`find_pending_mutation`, `latest_mutation`)."""
    await mutate_org(
        orgs,
        f"""
        ALTER TABLE {table}
        {mutation}
        WHERE ({where})
          AND ({{{_MUTATION_TAG_PARAM}:String}} = {{{_MUTATION_TAG_PARAM}:String}})
        SETTINGS mutations_sync = 0
        """,
        params={**params, _MUTATION_TAG_PARAM: tag},
        client=ch or _default_client(),
    )


async def kill_mutation(table: str, mutation_id: str, *, ch: _CHClient | None = None) -> None:
    """Drop a failing mutation, which would hold back every later one on the table."""
    db, name = split_table(table)
    await (ch or _default_client()).execute(
        "KILL MUTATION WHERE database = {db:String} AND table = {t:String}"
        " AND mutation_id = {id:String}",
        params={"db": db, "t": name, "id": mutation_id},
    )


# An erasure's delete of a table here is a lightweight DELETE, not a part rewrite.
# `ALTER TABLE … DELETE` rewrites every column of every part the predicate touches and
# rebuilds its skip indexes (a minute per mutation on a large `memory_embeddings`).
# `DELETE FROM` writes only the `_row_exists` mask: the rows vanish from every read (FINAL
# included) at once, and their bytes stay in the part until a merge rewrites it or the
# compaction pass (`erasure_reclaim`) applies the mask. The tables here are wide, hold
# large rows (a vector, a document, a message, an offloaded blob), or are narrow but large
# (both `read_receipts` stores, `memory_exposures` and `run_reads`, where one reader's
# rows sit in every monthly part, and `chunk_terms`). Every other table keeps the
# mutation: its rewrite is cheap, and the bytes leave when it finishes.
# No table here may carry a projection (tests/unit/test_clickhouse_mutation_inventory.py).
LIGHTWEIGHT_PURGE_TABLES: frozenset[str] = frozenset(
    {
        "loom.read_receipts",
        "loom.read_receipts_private",
        # A namespace's or a citer's credits sit in every monthly part, as receipts do.
        "loom.citation_credits",
        "loom.memory_exposures",
        "loom.run_reads",
        "loom.memory_embeddings",
        "loom.memory_chunks",
        "loom.code_answers",
        "loom.entity_vectors",
        "loom.knowledge_catalog_index",  # each line's vector; no projection
        "loom.chunks",
        "loom.chunk_terms",  # narrow but the plane's largest: one row a term of a chunk
        # a namespace's term statistics sit in every part of the table
        "loom.content_term_stats",
        # The coded copy of the chunks' vectors: a rewrite would rewrite every vector of
        # each part one user's rows sit in.
        "loom.chunk_ivf",
        # The coded copies of memory's `ivf` scopes, for the same reason.
        "loom.memory_ivf",
        "loom.memory_chunk_ivf",
        # Every generation of a namespace's centroids: a rewrite would rewrite the
        # centroids of every namespace whose generations share the part.
        "loom.vector_centroids",
        # An access mirror's sets, one row a distinct access list; no projection.
        "loom.vector_access_sets",
        "loom.code_chunks",
        "loom.code_summaries",
        "loom.code_paths_parts",  # rows of up to 4 MiB of a shipped index's body
        "loom.session_summaries",
        "loom.entity_summaries",
        "loom.memory_evidence",
        # A session saga's turns: one session's rows sit in a few parts of a wide table.
        "loom.conversations",
        "loom.conversation_embeddings",
        "loom.conversation_states",
        "loom.embedding_cache",
        "loom.instance_transfer_parts",  # rows of up to 4 MiB of a bundle's tar
        "loom.instance_transfers",  # a deleted transfer's older versions
        "loom.speaker_suppressions",  # a namespace's entries, a few KB each
        # The older versions of a membership row that named an erased user, beside the
        # rewrite that left them out: a few rows among every source's memberships.
        "loom.knowledge_group_members",
        # The older registry versions that named an erased accountable person: a few rows
        # among the org's, and the table has no projection.
        "loom.knowledge_sources",
        "loom.speaker_outside_rows",  # keys and hashes, a namespace's few
        # A code hook's events: one user's rows sit in every monthly part, and the
        # table has no projection.
        "loom.code_hook_events",
        # Derived from document text; a user's go by whole key, versions and all.
        "loom.document_parses",
        "loom.document_anchors",
        "loom.document_open_marks",
        "loom.document_marks",
        "loom.document_mark_events",
        "loom.document_rules",
        "loom.discussion_turns",
        "loom.memory",
        "loom.documents",
        "loom.document_label_heads",  # one narrow row a document; no projection
        "loom.context_blobs",
        "loom.document_links",
        "loom.document_link_targets",
        # A run's live state, its checks, its intents and its commit links: a person's rows
        # sit among every other run's.
        "loom.run_state",
        "loom.run_checks",
        "loom.run_intents",
        "loom.code_run_links",
        # Agents' held edits: a user's go whole, every version of a draft at once.
        "loom.document_drafts",
        # Wide rows (quotes of document text), no projection.
        "loom.decision_sources",
        "loom.decision_proposals",
        "loom.erasure_hold_waits",  # a wait row goes by whole key
        # Copies of a code namespace's declaration heads and member lines: every version
        # goes at once, and the table has no projection.
        "loom.ontology_code_refs",
        # Links, their target checks, aliases, facet values, derivation records and audit
        # samples: unpartitioned, so a namespace's rows sit in every part and a mutation
        # would rewrite them all; the user steps and the privacy purge delete them
        # lightweight too. No projection, for good.
        "loom.item_links",
        "loom.item_link_ends",
        "loom.link_target_checks",
        "loom.address_aliases",
        "loom.address_alias_owners",
        "loom.document_facets",
        "loom.document_facet_items",
        "loom.item_derivations",
        "loom.link_audit_labels",
        "loom.live_handles",  # wide rows of upstream rows, no projection
        # Answer records and labels: one user's rows sit in every monthly part, and the
        # table has no projection.
        "loom.answer_feedback",
        # A presenter's listings and the presenter sets that name a person: one person's
        # rows sit among every presenter's of each source, and neither has a projection.
        "loom.knowledge_presenter_listing",
        "loom.knowledge_presenter_sets",
        # Decision stratum tasks and their labels: one user's rows sit in every task's
        # part, and the table has no projection.
        "loom.decision_strata",
    }
)


async def run_lightweight_delete(
    table: str,
    *,
    where: str,
    params: dict[str, Any],
    ch: _CHClient | None = None,
    wait_s: float | None = None,
) -> MutationRow | None:
    """`DELETE FROM {table} WHERE {where}` with the same per-submission tag
    and the same system.mutations poll as `run_mutation`: ClickHouse runs a
    lightweight delete as a mutation over `_row_exists`, and its command
    carries the WHERE text verbatim, tag included."""
    return await _submit_and_wait(
        table,
        tag=mutation_tag(table, "LIGHTWEIGHT DELETE", where, params),
        statement=f"""
        DELETE FROM {table}
        WHERE ({where})
          AND ({{{_MUTATION_TAG_PARAM}:String}} = {{{_MUTATION_TAG_PARAM}:String}})
        SETTINGS lightweight_deletes_sync = 0
        """,
        params=params,
        ch=ch or _default_client(),
        wait_s=wait_s,
    )


async def delete_counted(ch: _CHClient, table: str, where: str, params: dict[str, Any]) -> int:
    """Count the rows of `table` matching `where`, then delete them with a lightweight
    delete when there are any: a step that deletes by whole key, whose keys it read first.
    The rows counted."""
    row = await ch.query_one(f"SELECT count() AS n FROM {table} WHERE {where}", params)
    n = int((row or {}).get("n") or 0)
    if n:
        await run_lightweight_delete(table, where=where, params=params, ch=ch)
    return n


async def run_keeper_delete(
    table: str, *, where: str, params: dict[str, Any], ch: _CHClient | None = None
) -> None:
    """`ALTER TABLE {table} DELETE WHERE {where}` on a KeeperMap table: a key drop
    that Keeper applies at once and that never appears in system.mutations, so
    there is nothing to tag or wait for."""
    await (ch or _default_client()).execute(
        f"ALTER TABLE {table} DELETE WHERE {where}", params=params
    )


def mutation_poll_s(elapsed: float) -> float:
    """The wait before the next read of `system.mutations`, `elapsed` seconds into a wait
    for a mutation: `_MUTATION_POLL_S`, then `_MUTATION_POLL_SLOW_S` past
    `_MUTATION_POLL_SLOW_AFTER_S`."""
    return _MUTATION_POLL_S if elapsed < _MUTATION_POLL_SLOW_AFTER_S else _MUTATION_POLL_SLOW_S


async def wait_for_mutation(
    table: str,
    tag: str,
    *,
    ch: _CHClient | None = None,
    wait_s: float | None = None,
    pending_only: bool = False,
    cluster: str | None = None,
) -> MutationRow | None:
    """Poll every replica's system.mutations until the command carrying `tag` is done on
    each of them. With `pending_only` every poll reads the pending commands alone, and
    the wait ends at the first that lists none, the first poll too: for a tag several
    commands carry (a saga's prefix), where the newest command listed may be a finished
    one. `cluster`: the servers to ask (`replica_cluster`), read here when None. A
    replica that does not answer fails the poll, and so the step (`ReplicaUnreachable`).
    Inside `cut_at` the wait also ends at the block's end (`WaitCut`)."""
    ch = ch or _default_client()
    if cluster is None:
        cluster = await replica_cluster(ch)
    sql, params = _mutation_read(cluster, table, tag, pending_only=pending_only)
    budget = float(settings.erasure_mutation_wait_s if wait_s is None else wait_s)
    started = time.monotonic()
    seen = False
    # The polls in a row that report a failure: when the first came, and how many of them
    # named a reason other than running out of memory.
    failing_since: float | None = None
    failing = 0
    last_reason = ""
    while True:
        rows = await replica_rows(ch, cluster, sql, params)
        row = rows[0] if rows else None
        elapsed = time.monotonic() - started
        if row is None:
            if pending_only:  # none was pending, or the last one is done
                return None
            if seen or elapsed >= _MUTATION_FIRST_SEEN_GRACE_S:
                if not seen:
                    log.warning(
                        "erasure: mutation %s on %s never appeared in system.mutations "
                        "within %.0fs; the residue census decides",
                        tag,
                        table,
                        _MUTATION_FIRST_SEEN_GRACE_S,
                    )
                return None
        else:
            if pending_only and not seen:
                log.info(
                    "erasure: mutation %s on %s is still pending (parts_to_do=%s); waiting for it",
                    row.get("mutation_id"),
                    table,
                    row.get("parts_to_do"),
                )
            seen = True
            if int(row.get("is_done") or 0):
                return cast("MutationRow", dict(row))
            reason = str(row.get("latest_fail_reason") or "")
            if not reason:
                failing_since = None
                failing = 0
            else:
                last_reason = reason
                if failing_since is None:
                    failing_since = elapsed
                    # Logged when the polls begin to report a failure, not at every poll.
                    log.warning(
                        "erasure: mutation %s on %s failed on a part; the step waits "
                        "while ClickHouse retries it: %s",
                        row.get("mutation_id"),
                        table,
                        reason,
                    )
                # A part that ran out of memory is one ClickHouse retries once the server
                # has room, so its poll does not count toward `_MUTATION_FAIL_POLLS`.
                if error_code(reason) != MEMORY_LIMIT_EXCEEDED_CODE:
                    failing += 1
                if failing >= _MUTATION_FAIL_POLLS:
                    raise MutationFailed(
                        f"mutation {row.get('mutation_id')} on {table} keeps failing: {reason}"
                    )
                if elapsed - failing_since >= _MUTATION_FAIL_WAIT_S:
                    raise MutationFailed(
                        f"mutation {row.get('mutation_id')} on {table} has failed for "
                        f"{elapsed - failing_since:.0f}s: {reason}"
                    )
        if elapsed >= budget:
            last_failure = f"; last failure: {last_reason}" if last_reason else ""
            raise MutationStillRunning(
                f"mutation {tag} on {table} still running after {elapsed:.0f}s "
                f"(parts_to_do={row.get('parts_to_do') if row else '?'}{last_failure})"
            )
        left = cut_left()
        if left <= 0:
            # What a caller reads: no statement tag or table, as `caller_text` shows it.
            raise WaitCut("a wait for a mutation reached the end of its worker pass")
        await asyncio.sleep(min(mutation_poll_s(elapsed), left))


def ns_list_predicate(where: str) -> str:
    """`namespace = {ns:String}` → `namespace IN {ns:Array(String)}`, inside a longer
    column name too (`memory_namespace`), and the same for a label item's `mirror` and a
    shadow's clusters (`SHADOW_CLUSTERS_EQ`); `has(namespaces_read, {ns:String})` →
    `hasAny(namespaces_read, {ns:Array(String)})`, and the same for a precedent's
    `window_namespaces`."""
    return (
        where.replace(SHADOW_CLUSTERS_EQ, SHADOW_CLUSTERS_IN)
        .replace(NS_EQ, NS_IN)
        .replace(MIRROR_NS_EQ, MIRROR_NS_IN)
        .replace(READ_NS_HAS, READ_NS_HAS_ANY)
        .replace(WINDOW_NS_HAS, WINDOW_NS_HAS_ANY)
    )


def namespaces_of(namespace: str | Sequence[str]) -> list[str]:
    return [namespace] if isinstance(namespace, str) else [str(x) for x in namespace]


# Run between a step's count and its mutation, when the count is above zero, with the
# mutation's WHERE and parameters as the statement runs them.
BeforeMutation = Callable[[str, dict[str, Any]], Awaitable[None]]


async def count_then_mutate(
    table: str,
    *,
    count_where: str,
    mutation: str,
    mutation_where: str,
    params: dict[str, Any],
    final: bool = True,
    set_now_param: str = "now",
    before_mutation: BeforeMutation | None = None,
    ch: _CHClient | None = None,
) -> int:
    """Generic erasure step: count, then ALTER UPDATE/DELETE.

    `mutation` is the body after `ALTER TABLE {table}` — e.g.
    `UPDATE tombstoned_at = {now:DateTime}` or `DELETE`. Adds `now` to
    params automatically if `set_now_param` is referenced. Returns row count.
    A `DELETE` of a table in `LIGHTWEIGHT_PURGE_TABLES` is a lightweight delete. Both
    WHEREs carry the legal-hold filter of the block (`doc_filter_sql`). With rows to
    change, `before_mutation` runs first, and an error it raises stops the step.
    """
    ch = ch or _default_client()
    # A list of namespaces in `ns`: the same predicate, once, over every
    # namespace of the scope — one mutation per table for the whole list
    # instead of one saga per namespace.
    if isinstance(params.get("ns"), (list, tuple)):
        count_where = ns_list_predicate(count_where)
        mutation_where = ns_list_predicate(mutation_where)
        params = {**params, "ns": [str(x) for x in params["ns"]]}
    held_sql, held_params = doc_filter_sql(table)
    if held_sql:
        count_where = f"({count_where}){held_sql}"
        mutation_where = f"({mutation_where}){held_sql}"
        params = {**params, **held_params}
    final_clause = "FINAL" if final else ""
    row = await ch.query_one(
        f"""
        SELECT count() AS n FROM {table} {final_clause}
        WHERE {count_where}
        """,
        params=params,
    )
    n = int(row["n"]) if row else 0
    if n == 0:
        return 0
    if before_mutation is not None:
        await before_mutation(mutation_where, params)
    if mutation == "DELETE" and table in LIGHTWEIGHT_PURGE_TABLES:
        await run_lightweight_delete(table, where=mutation_where, params=params, ch=ch)
    else:
        stamp = {}
        if set_now_param in mutation and set_now_param not in params:
            stamp[set_now_param] = _now_naive()
        await run_mutation(
            table, mutation=mutation, where=mutation_where, params=params, stamp=stamp, ch=ch
        )
    return n


async def tombstone_scoped(
    table: str,
    *,
    org: str,
    scope_where: str,
    params: dict[str, Any],
    ch: _CHClient | None,
    final: bool = True,
) -> int:
    """Stamp `tombstoned_at` on the scope's live rows of a version table. An erasure
    deletes every row it reaches; a user erasure stamps the user's `loom.memory` rows
    first so no read serves them while its later steps still find the user's keys in
    them, and `memory.retire` deletes them. A row step of a user erasure stamps the rows
    its stamp names, among those it deletes, before it reads their keys, with
    `final=False`: its count is of the stored rows the stamp would change, as
    `delete_scoped` counts its own, and it only decides whether the stamp is sent."""
    where = f"org = {{org:String}} AND tombstoned_at IS NULL AND {scope_where}"
    return await count_then_mutate(
        table,
        count_where=where,
        mutation="UPDATE tombstoned_at = {now:DateTime}",
        mutation_where=where,
        params={"org": org, **params},
        final=final,
        ch=ch,
    )


# A row tombstoned at or before `{cut}`: what an older build's erasure stamped
# (`stamped.py`).
TOMBSTONED_BY = "tombstoned_at <= {cut:DateTime}"


def scoped_delete_bound_s() -> float:
    """The longest one `delete_scoped` runs under `statement_timeout(write_limit_s())`:
    its count, its read for a pending mutation, its submit and its last poll, each under
    the write limit, and its wait for the mutation with the slow poll that may pass it."""
    return 4 * write_limit_s() + settings.erasure_mutation_wait_s + _MUTATION_POLL_SLOW_S


async def delete_scoped(
    table: str,
    *,
    org: str,
    scope_where: str,
    params: dict[str, Any],
    ch: _CHClient | None,
    tombstoned_by: datetime | None = None,
    before_delete: BeforeMutation | None = None,
) -> int:
    """Delete every row of the scope, a tombstoned one too: counted without FINAL, as
    the census counts them. With `tombstoned_by`, only the rows tombstoned by then;
    `before_delete` runs between the count and the delete (`count_then_mutate`)."""
    where = f"org = {{org:String}} AND {scope_where}"
    if tombstoned_by is not None:
        where += f" AND {TOMBSTONED_BY}"
        params = {**params, "cut": tombstoned_by}
    return await count_then_mutate(
        table,
        count_where=where,
        mutation="DELETE",
        mutation_where=where,
        params={"org": org, **params},
        final=False,
        before_mutation=before_delete,
        ch=ch,
    )
