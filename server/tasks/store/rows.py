"""The rows the task inbox statements read and write, and a task row's columns.

TypedDicts, not classes: a row read here is copied forward into the next
version row column for column (the ReplacingMergeTree rule), so it stays the
dict the driver returns. ``task_id`` and ``parent_task_id`` are UUID columns:
the driver reads them as ``uuid.UUID``, the handlers write them as ``str``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, NamedTuple, NotRequired, TypedDict
from uuid import UUID

from server.core import set_ids
from server.tasks.domain.states import Disclosure, PolicyMode, RunStatus, TaskStatus

# A `loom.tasks` row's columns, which the ClickHouse and the Postgres store both read.
TASK_COLS = (
    "org, inbox, namespace, task_id, kind, priority, disclosure, status, reason, "
    "blocked_on, not_before, resume_at, deadline, defer_count, title, brief, "
    "from_agent, from_subject, origin, parent_task_id, idempotency_key, owner, "
    "attempt, fence, lease_until, outcome, last_actor, created_at, updated_at, "
    "version, is_deleted, item_set_id, kept_person, readers"
)

TASK_FIELDS: tuple[str, ...] = tuple(c.strip() for c in TASK_COLS.split(","))
# A row's line.
LINE_COLUMNS: Final = ("item_set_id", "kept_person", "readers")
# The columns a reader's check reads of a row (`per_item`): its line, and its kind, since a
# question's answer is read by its own rule. A read projects them whatever it asked for.
CHECKED_COLUMNS: Final = ("kind", *LINE_COLUMNS)


# The item sets of labelled lines one read checks: a list or a pull past it leaves out every
# labelled line (`per_item.listed`, `per_item.pull_admitted`), and a count correction past
# that many (group, item set) pairs subtracts every labelled line of each group
# (`labelled_counts`).
LINE_SETS_MAX: Final = 1_000  # not a setting: a bound on one statement


@dataclass(frozen=True, slots=True)
class LeftOut:
    """The rows a read leaves out for its caller: the labelled lines whose item set is one
    of `sets`, or every labelled line with `every`, and, with `readers` (the caller's
    identities, `per_item.identities`), every row whose `readers` names none of them. A
    kept line is never left out for its items: its row shows with a placeholder for its
    text. `readers` None reads every row's readers, as a read with auth off does."""

    sets: tuple[int, ...] = ()
    every: bool = False
    readers: tuple[str, ...] | None = None


# A read that leaves out no row.
NONE_LEFT_OUT: Final = LeftOut()


def per_item_candidates(left: LeftOut, params: dict[str, Any], *, prefix: str = "") -> str:
    """The ClickHouse condition of a `loom.tasks` or `loom.task_events` read that leaves out
    `left`'s rows after `prefix` ('' when it leaves out none), binding `left_out_sets` and
    `line_readers` in `params`."""
    conds = []
    if left.readers is not None:
        params["line_readers"] = list(left.readers)
        conds.append("(empty(readers) OR hasAny(readers, {line_readers:Array(String)}))")
    if left.every:
        conds.append("(item_set_id = 0 OR kept_person != '')")
    elif left.sets:
        params["left_out_sets"] = list(left.sets)
        conds.append(
            "(item_set_id = 0 OR kept_person != '' "
            "OR NOT has({left_out_sets:Array(UInt64)}, item_set_id))"
        )
    return prefix + " AND ".join(conds) if conds else ""


def per_item_candidates_pg(left: LeftOut, args: list[Any], *, prefix: str = "") -> str:
    """`per_item_candidates` under the Postgres authority: its arguments are appended to
    `args` and numbered after those already there, each item set id bound as the bigint
    Postgres stores it as (`set_ids.pg_int64`)."""
    conds = []
    if left.readers is not None:
        args.append(list(left.readers))
        conds.append(f"(cardinality(readers) = 0 OR readers && ${len(args)}::text[])")
    if left.every:
        conds.append("(item_set_id = 0 OR kept_person <> '')")
    elif left.sets:
        args.append([set_ids.pg_int64(i) for i in left.sets])
        conds.append(
            "(item_set_id = 0 OR kept_person <> '' "
            f"OR NOT (item_set_id = ANY(${len(args)}::bigint[])))"
        )
    return prefix + " AND ".join(conds) if conds else ""


def is_uuid(value: Any) -> bool:
    """A task id the statements can bind as a UUID; anything else is "no such task",
    never a parse error out of the database (a well-formed body with a made-up id must
    read as not found, never as a 5xx)."""
    return bool(canonical_task_id(value))


def canonical_task_id(value: Any) -> str:
    """A task id as `toString(task_id)` answers it (lower case, hyphenated); '' for one
    that is no UUID."""
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return ""


class InboxRow(TypedDict):
    """One ``loom.task_inboxes`` version (``INBOX_COLS``)."""

    org: str
    inbox: str
    owner_agent: str
    owner_namespace: str
    description: str
    posters: list[str]
    accept_disclosure: list[str]
    default_lease_seconds: int
    max_attempts: int
    max_defers: int
    triage_escalate_after_seconds: int
    webhook_url: str
    webhook_secret_ref: str
    created_by: str
    created_at: datetime
    updated_at: datetime
    version: int
    is_deleted: int


class PolicyRow(TypedDict):
    """One ``loom.task_poster_policies`` version (``POLICY_COLS``)."""

    org: str
    inbox: str
    poster: str
    kind: str
    mode: PolicyMode
    daily_cap: int
    require_evidence: list[str]
    promote_after: int
    require_human: int
    streak: int
    set_by: str
    set_at: datetime
    version: int
    is_deleted: int


class TaskRow(TypedDict, total=False):
    """One ``loom.tasks`` version (``TASK_COLS``). Not total: a list read
    projects the columns its caller asked for."""

    org: str
    inbox: str
    namespace: str
    task_id: str | UUID
    kind: str
    priority: int
    disclosure: Disclosure
    status: TaskStatus
    reason: str
    blocked_on: str
    not_before: datetime | None
    resume_at: datetime | None
    deadline: datetime | None
    defer_count: int
    title: str
    brief: str
    from_agent: str
    from_subject: str
    origin: str
    parent_task_id: str | UUID | None
    idempotency_key: str
    owner: str
    attempt: int
    fence: int
    lease_until: datetime | None
    outcome: str
    last_actor: str
    created_at: datetime
    updated_at: datetime
    version: int
    is_deleted: int
    # The line of the row's outcome and reason (migration 466): its item set, 0 for none,
    # and the one identity that reads their text, '' for every reader its items admit.
    item_set_id: int
    kept_person: str
    # A question's readers (migration 468): when set, the only identities served the row
    # at all, the question's person and its poster (`per_item.identities`).
    readers: list[str]
    # A question's asking run and person, computed by ClickHouse from the brief: read
    # through TASK_READ_FIELDS and the question statements, never written.
    q_run_namespace: str
    q_run_id: str
    q_addressed_to: str


class TaskEventRow(TypedDict):
    """One ``loom.task_events`` row (``EVENT_COLS``)."""

    org: str
    inbox: str
    namespace: str
    task_id: str | UUID
    seq: int
    event: str
    from_status: str
    to_status: str
    actor: str
    agent: str
    from_subject: str
    fence: int
    version: int
    reason: str
    patch: str
    note: str
    ts: datetime
    # Ordinary task writes use the DDL defaults; budget warnings set their scope.
    user_id: NotRequired[str]
    session_id: NotRequired[str]
    source_class: NotRequired[str]
    # The line of the event's note, reason and patch, as on the task row, and for a
    # question's event its readers.
    item_set_id: NotRequired[int]
    kept_person: NotRequired[str]
    readers: NotRequired[list[str]]


class EventPage(NamedTuple):
    """A cursor read: the events its reader is served and two positions. A seq is the
    server's clock when its event was stored, so only `shown` is ever answered."""

    events: list[TaskEventRow]
    # Where a read of the same cursor goes on from: past every event this one read, served
    # or not, so a read never reads again what its reader is never served. It can be the
    # seq of such an event, so the server keeps it to itself.
    read_to: int
    # What a reader may be answered: the read's bound when it read every event up to it
    # (the server's clock less the lag), else the last event served, else 0. It tells
    # nothing of an event the reader is not served.
    shown: int
    # Whether the read stopped at its limit or its pages.
    more: bool
    # Whether the read passed a stored event it does not return, one its reader is not
    # served or a second copy. The server keeps it to itself, as `read_to`.
    passed: bool = False


class StaleTriageRow(TypedDict):
    """A triage task past its inbox's escalation threshold."""

    org: str
    inbox: str
    namespace: str
    task_id: str | UUID
    from_subject: str
    created_at: datetime
    after_s: int


class MissingLeaseRow(TypedDict):
    """A todo or triage task with no lease row."""

    task_id: str
    org: str
    inbox: str
    fence: int


class StrayLeaseRow(TypedDict):
    """An idle or expired lease row that disagrees with its task: `found` is '' when no
    task holds the id."""

    task_id: str
    owner: str
    lease_fence: int
    found: str
    status: str
    fence: int


class SweepCandidates(TypedDict):
    """What one sweep acts on."""

    expired: list[TaskRow]
    resume: list[TaskRow]
    stale_triage: list[StaleTriageRow]


class InboxCountRow(TypedDict):
    """Tasks per (inbox, status, blocked_on, for_me) and the oldest one's age."""

    inbox: str
    status: str
    blocked_on: str
    for_me: int
    n: int
    oldest: datetime


class LabelledCountRow(TypedDict):
    """Labelled lines per `InboxCountRow` group and item set (0: every set of the group),
    and with `hidden` the rows whose readers leave the caller out (item set 0)."""

    inbox: str
    status: str
    blocked_on: str
    for_me: int
    item_set_id: int
    hidden: int
    n: int


class QuestionCountRow(TypedDict):
    """Open questions per (namespace, inbox, for_me) and the oldest one's age."""

    namespace: str
    inbox: str
    for_me: int
    n: int
    oldest: datetime


class OpenQuestionRow(TypedDict):
    """An open question as the namespace worklist lists it: no title, no brief."""

    task_id: str | UUID
    inbox: str
    from_agent: str
    addressed: str
    created_at: datetime
    # The question's line, which the caller's check reads (`per_item.served`).
    item_set_id: NotRequired[int]
    kept_person: NotRequired[str]


class OpenCountRow(TypedDict):
    """The open questions one run asked that wait in one namespace: how many, when the
    oldest was asked, and that question's id and inbox."""

    run_ns: str
    rid: str
    namespace: str
    n: int
    oldest: datetime
    oldest_q: tuple[str, str]
    # The item set of the group's labelled questions, 0 for the others
    # (`per_item.counted_groups` folds the groups its caller is served).
    line_set: NotRequired[int]


class TaskWaitRow(TypedDict):
    """A task blocked on a person, and when it last changed."""

    inbox: str
    tid: str
    updated_at: datetime


class ServiceAccountRow(TypedDict):
    name: str
    sa_subject: str
    namespaces: list[str]
    roles: list[str]
    ns_roles: str
    kind: str
    client: str
    created_by: str
    created_at: datetime


class GrantSubjectRow(TypedDict):
    subject: str
    namespace: str
    role: str


class WebhookInboxRow(TypedDict):
    """An inbox the delivery worker posts to."""

    org: str
    inbox: str
    owner_namespace: str
    webhook_url: str
    webhook_secret_ref: str


class WebhookCursorRow(TypedDict):
    """One ``loom.task_webhook_cursor`` version (``WEBHOOK_CURSOR_COLS``)."""

    org: str
    inbox: str
    # The next notice's `since_seq`: a position a notice's receiver may be told of.
    last_seq: int
    # Where the next read goes on from, past events no notice carries; 0 on a row an older
    # build wrote, which reads on from `last_seq`.
    read_seq: int
    attempts: int
    next_try_at: datetime
    last_status: int
    version: int


class RunLedgerRow(TypedDict, total=False):
    """One ``loom.agent_runs`` version. Not total: a row read from a replica
    behind the grade columns (or a test fake) lacks them."""

    org: str
    namespace: str
    agent: str
    user_id: str
    session_id: str
    run_id: str
    goal: str
    user_request: str
    expected_outcome: str
    environment: str
    model: str
    consumer: str
    status: RunStatus
    started_at: datetime
    completed_at: datetime | None
    duration_ms: int
    final_response: str
    confidence: float
    memories_used: list[str]
    memories_written: list[str]
    metadata: str
    grade: str
    grade_source: str
    grade_reason: str
    grade_ref: str
    graded_at: datetime | None
    budget_usd: float
    budget_seconds: int
    # The version named beside each key of `memories_used`; empty when none was named.
    used_versions: list[int]
    # The change summary as JSON (`done`, `dropped`); '' when the run has none.
    summary: str
    # The requirements run.begin was given, as a JSON list of `{id, text}`.
    requirements: str
    # The line of `final_response` and `summary` (migration 466): its item set, 0 for
    # none, and the one identity that reads their text, '' for every reader its items admit.
    item_set_id: int
    kept_person: str
    # Present when the writer sets it (a session run's first begin from its start, the
    # idle close, a session brief's summary fill and an agent's report from the row each
    # read, the curator's rows from `PASS_VERSION_BASE`) or the row was read with it
    # (`fetch_run(versioned=True)`, the idle sweep's picks). Every other write takes the
    # server's clock.
    version: int


class RunStateRow(TypedDict, total=False):
    """One ``loom.run_state`` version (``RUN_STATE_COLUMNS``). Not total: a write builds
    it from a stored row, a seed or a begin, and `insert_state` refuses one without
    ``version``."""

    org: str
    namespace: str
    agent: str
    user_id: str
    session_id: str
    run_id: str
    actor: str
    source_class: str
    client: str
    repo_id: str
    repo_name: str
    branch: str
    head_sha: str
    base_commit: str
    task_id: str
    task_inbox: str
    status: str
    closed_at: datetime | None
    presence: str
    turn_open: bool | None
    turn_changed_at: datetime | None
    waiting: str
    waiting_since: datetime | None
    signal_seq: int
    live_signal_at: datetime | None
    last_activity_at: datetime
    doing: str
    last_action: str
    item_set_id: int
    kept_person: str
    started_at: datetime
    updated_at: datetime
    version: int


class RunCheckRow(TypedDict):
    """One ``loom.run_checks`` version (``RUN_CHECK_COLUMNS``): the run's identity tuple,
    the writer's ``actor``, the check it reported and the line its command and summary
    are stored with."""

    org: str
    namespace: str
    agent: str
    user_id: str
    session_id: str
    run_id: str
    check_id: str
    actor: str
    source_class: str
    name: str
    command: str
    result: str
    summary: str
    item_set_id: int
    kept_person: str
    requirement: str
    source: str
    subagent: str
    ran_at: datetime
    duration_ms: int
    recorded_at: datetime
    version: int


class RunIntentRow(TypedDict):
    """One ``loom.run_intents`` row as a write inserts it (``RUN_INTENT_COLUMNS``): every
    column, since the table merges rows of one key by the column's function and a missing
    one would read as its default."""

    org: str
    repo_id: str
    path: str
    symbol: str
    namespace: str
    run_id: str
    source: str
    kind: str
    agent: str
    user_id: str
    session_id: str
    actor: str
    source_class: str
    branch: str
    summary: str
    # The line of `summary` (migration 466), as on a task row.
    item_set_id: int
    kept_person: str
    subagent: str
    first_seen: datetime
    last_seen: datetime
