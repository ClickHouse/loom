"""``task.*`` reads: get, list, counts, history and the updates cursor."""

from __future__ import annotations

import functools
import time

from server.auth import namespace_labels
from server.code.app.call_identity import own_actor_spellings
from server.knowledge.app.readable import readable_subset
from server.tasks.api.models_task import (
    MAX_WAIT_SECONDS,
    SEQ_MAX,
    InboxCount,
    QuestionCount,
    TaskCountsInput,
    TaskCountsOutput,
    TaskGetInput,
    TaskGetOutput,
    TaskHistoryInput,
    TaskHistoryOutput,
    TaskListInput,
    TaskListOutput,
    TaskUpdatesInput,
    TaskUpdatesOutput,
)
from server.tasks.app import per_item
from server.tasks.app import wakeups as task_wakeups
from server.tasks.app.common import (
    _caller_subject,
    _event_payload,
    _hidden_kinds,
    _invalid,
    _load_readable_inbox,
    _loads,
    _payload,
    _poster_cursor_subject,
    _readable,
    _warning_read_filters,
)
from server.tasks.domain import cursors as task_cursors
from server.tasks.domain.reminders import REMINDER_KIND
from server.tasks.store import questions as questions_store
from server.tasks.store import repo as repo
from server.tasks.store.rows import CHECKED_COLUMNS, LINE_COLUMNS, TaskEventRow


async def handle_task_get(input: TaskGetInput) -> TaskGetOutput:
    task = await repo.fetch_task(input.org, input.task_id)
    if task is None or not await _readable(task):
        return TaskGetOutput(found=False, task=None)
    admitted = await per_item.admitted_answers(input.org, (task,))
    return TaskGetOutput(found=True, task=_payload(task, admitted))


async def handle_task_list(input: TaskListInput) -> TaskListOutput:
    me = await own_actor_spellings(input.org) if input.for_me else None
    if input.posted_by_me:
        subject = _caller_subject(input.org)
        if not subject:
            return TaskListOutput(tasks=[], truncated=False)
        rows = await per_item.listed(
            input.org,
            lambda left: repo.list_tasks(
                input.org,
                from_subject=subject,
                statuses=list(input.statuses) or None,
                kinds=input.kinds or None,
                # A reminder has no poster side, whatever the token's subject is.
                exclude_kinds=sorted({REMINDER_KIND, *(_hidden_kinds() or ())}),
                limit=input.limit + 1,
                fields=input.fields or None,
                newest_first=input.newest_first,
                for_me=me,
                left_out=left,
            ),
        )
    else:
        if not input.inbox:
            raise _invalid("name an inbox or set posted_by_me")
        await _load_readable_inbox(input.org, input.inbox)
        rows = await per_item.listed(
            input.org,
            lambda left: repo.list_tasks(
                input.org,
                inbox=input.inbox,
                statuses=list(input.statuses) or None,
                kinds=input.kinds or None,
                exclude_kinds=_hidden_kinds(),
                posted_by=input.posted_by,
                owner=input.owner,
                limit=input.limit + 1,
                fields=input.fields or None,
                newest_first=input.newest_first,
                for_me=me,
                left_out=left,
            ),
        )
    truncated = len(rows) > input.limit
    rows = rows[: input.limit]
    admitted = await per_item.admitted_answers(input.org, rows)
    out = []
    for r in rows:
        if input.fields:
            d = dict(r)
            for k in ("brief", "outcome"):
                if k in d:
                    d[k] = _loads(d[k], {})
            # The line's text as the caller reads it; its columns are the server's own.
            reason, outcome = per_item.task_text(r, d.get("outcome"), admitted)
            if "reason" in d:
                d["reason"] = reason
            if "outcome" in d:
                d["outcome"] = outcome
            for k in CHECKED_COLUMNS:
                if k not in input.fields or k in LINE_COLUMNS:
                    d.pop(k, None)
            d["task_id"] = str(d.get("task_id", ""))
            out.append(d)
        else:
            # As it is: the transport makes the JSON-mode dump of the answer, and cuts a
            # brief or an outcome its encoder cannot write.
            out.append(_payload(r, admitted).model_dump())
    return TaskListOutput(tasks=out, truncated=truncated)


async def handle_task_counts(input: TaskCountsInput) -> TaskCountsOutput:
    """Count tasks by status for one inbox or every inbox of a namespace."""

    me = await own_actor_spellings(input.org)
    if input.inbox:
        await _load_readable_inbox(input.org, input.inbox)
        rows = await per_item.counts(input.org, inbox=input.inbox, me=me)
    else:
        rows = await per_item.counts(input.org, namespace=input.namespace, me=me)
    questions: list[QuestionCount] = []
    read: list[str] = []
    if input.question_namespaces:
        # readable_subset answers the body namespace first, which only a caller that names
        # it asked about; an unreadable name is left out, never refused.
        subset = await readable_subset(input.org, input.namespace, input.question_namespaces)
        read = subset if input.namespace in input.question_namespaces else subset[1:]
        left = await per_item.sets_left_out(
            input.org, lambda: questions_store.question_line_sets(input.org, read)
        )
        counted = await questions_store.question_counts(input.org, read, me, left=left)
        questions = [
            QuestionCount(
                namespace=str(r["namespace"]),
                inbox=str(r["inbox"]),
                for_me=bool(r["for_me"]),
                n=int(r["n"]),
                oldest=r.get("oldest"),
            )
            for r in counted
        ]
    return TaskCountsOutput(
        counts=[
            InboxCount(
                inbox=r["inbox"],
                status=str(r["status"]),
                blocked_on=str(r.get("blocked_on") or ""),
                for_me=bool(r.get("for_me", 1)),
                n=int(r["n"]),
                oldest=r.get("oldest"),
            )
            for r in rows
        ],
        questions=questions,
        question_namespaces_read=read,
    )


async def handle_task_history(input: TaskHistoryInput) -> TaskHistoryOutput:
    """Return a task's event history (posted, accepted, claimed, progress, finished, ...)."""

    task = await repo.fetch_task(input.org, input.task_id)
    if task is None or not await _readable(task):
        return TaskHistoryOutput(found=False, events=[])
    # One event past the limit says whether the task has more.
    rows = await repo.task_history(
        input.org,
        input.task_id,
        inbox=str(task["inbox"]),
        since_seq=input.since_seq,
        limit=input.limit + 1,
        keep=functools.partial(per_item.served, input.org),
    )
    return TaskHistoryOutput(
        found=True,
        events=[_event_payload(r) for r in rows[: input.limit]],
        truncated=len(rows) > input.limit,
    )


async def handle_task_updates(input: TaskUpdatesInput) -> TaskUpdatesOutput:
    """The sender's cursor (events on tasks this caller posted), or with
    ``inbox`` the owner's stream. Long-polls like ``task.pull``."""

    if input.inbox:
        await _load_readable_inbox(input.org, input.inbox)
        key = task_wakeups.inbox_key(input.org, input.inbox)
        subject = None
    else:
        subject = _poster_cursor_subject(input.org, input.from_subject)
        key = task_wakeups.poster_key(input.org, subject)
    started = time.monotonic()
    deadline = started + input.wait_seconds
    # A read that stopped at its pages reads on at once, appending, whatever the wait, up
    # to the longest wait: neither the answer's cursor nor its size tells of the events
    # the caller is not served that it passed.
    reads_until = started + MAX_WAIT_SECONDS
    warning_scope = _warning_read_filters()
    # `cursor` goes on past the events the caller is not served, so a wake never reads them
    # again; `shown`, the answer, is a bound a read read to or an event served.
    cursor = shown = input.since_seq
    rows: list[TaskEventRow] = []
    while True:
        # Each pass checks the items' lists anew, not on what an earlier pass found.
        namespace_labels.renew_items_memo()
        page = await repo.events_since(
            input.org,
            # No store holds a seq past `SEQ_MAX`, so the read takes a cursor past it as it:
            # no event is after either.
            since_seq=min(cursor, SEQ_MAX),
            lag_s=task_cursors.LAG_SECONDS,
            inbox=input.inbox,
            from_subject=subject,
            warning_scope=warning_scope,
            limit=input.limit - len(rows),
            keep=functools.partial(per_item.events_served, input.org),
        )
        rows += page.events
        cursor, shown = max(cursor, page.read_to), max(shown, page.shown)
        now = time.monotonic()
        if page.more:
            if len(rows) >= input.limit or now >= reads_until:
                break
        elif rows or now >= deadline:
            break
        else:
            await task_wakeups.wait(key, deadline - now)
    return TaskUpdatesOutput(
        events=[_event_payload(r) for r in rows],
        next_seq=shown,
        waited_ms=int((time.monotonic() - started) * 1000),
    )
