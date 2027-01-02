"""SQL for questions: tasks of kind `question` in `questions-` inboxes of `loom.tasks`.

`inbox LIKE 'questions-%'` is a prefix of the sort key `(org, inbox, task_id)`, so each
statement reads question inboxes only; a read by namespace reads only the question
inboxes the namespace owns. A question's `kind`, `inbox`, `namespace` and the `q_`
columns computed from its brief are the same in every version of the row
(`server.tasks.domain.questions`): they sit in PREWHERE under FINAL, and `status` and
`is_deleted`, which change, are filtered after it. Under the Postgres authority each read
is `pg_tasks`' over Postgres's `loom.tasks`.

A question carries the line of the reads it was asked after: its readers, which a read
binds as `left.readers` (`rows.per_item_candidates`), and its item set. The app leaves the
refused sets out of a list's rows (`per_item.served`), out of a namespace count by binding
them (`question_line_sets`, then `left.sets`), and out of a run's count by its groups,
one per item set of the labelled questions it counts (`per_item.counted_groups`). The
sixth-question limit (`open_for_run`) counts every open question, served or not.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from server.core import pg
from server.core.ch_params import one_of
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.tasks.store import pg_tasks
from server.tasks.store.rows import (
    LINE_SETS_MAX,
    NONE_LEFT_OUT,
    TASK_COLS,
    LeftOut,
    OpenCountRow,
    OpenQuestionRow,
    QuestionCountRow,
    TaskRow,
    per_item_candidates,
)

# The rows `question_counts` answers: one per (namespace, inbox, for_me).
COUNT_ROWS = 1000  # not a setting: a bound on one statement, not a knob
# The rows an `open_counts_by_run` slice answers: one per run, question namespace and
# labelled item set (`line_set`), each holding at least one of the run's open questions,
# so at most six per run that holds a bound id (a run holds at most six open questions:
# five, and one more after a race). `run.active` binds at most 5,000 ids (`FLEET_ROWS`),
# so the bound holds three runs of each id with six such rows each, and a run's questions
# mostly wait in its own namespace with no item set, one row. A cut, with no ORDER BY,
# would drop arbitrary runs' rows.
OPEN_COUNT_ROWS = 100_000  # not a setting: six rows a run, at the fleet read's 5,000 ids

# The statements filtered by the `q_run_id` bloom index skip granules exactly: a skipped
# granule holds no version of a matching question, because every version of a question
# carries the run its brief named. So FINAL over the kept granules picks the row it would
# pick over all of them, and the exact mode's re-read of intersecting ranges is not needed.
_RUN_FILTER = (
    "PREWHERE org = {org:String} AND inbox LIKE 'questions-%' AND kind = 'question' "
    "AND q_run_namespace = {run_ns:String} AND q_run_id = {rid:String} "
)
_BLOOM_EXACT_OFF = "SETTINGS use_skip_indexes_if_final_exact_mode = 0"

# The question inboxes the namespaces `nss` own: a question's namespace is its inbox's
# owner, so a read by namespace reads these inboxes' sort-key ranges, not the question
# history of the whole org. An inbox's owner never changes (`inbox.register` refuses
# another one), so any version of its row names it and the read needs no FINAL.
_OWNED_INBOXES = (
    "inbox IN (SELECT inbox FROM loom.task_inboxes WHERE org = {org:String} "
    "AND inbox LIKE 'questions-%' AND owner_namespace IN {nss:Array(String)})"
)
# The item set a run's count groups a question by: its own for a labelled question, which
# the caller's check may refuse, 0 for every other.
_LINE_SET = "if(item_set_id != 0 AND kept_person = '', item_set_id, toUInt64(0)) AS line_set"
# The open questions of the namespaces `nss`, read by the inboxes they own.
_OPEN_IN = (
    f"PREWHERE org = {{org:String}} AND {_OWNED_INBOXES} AND kind = 'question' "
    "AND namespace IN {nss:Array(String)} "
    "WHERE status = 'blocked' AND is_deleted = 0"
)


async def open_for_run(
    org: str, run_ns: str, run_id: str, *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The open questions a run asked, oldest first: `task_id`, `title` and the line
    (`item_set_id`, `kept_person`, `readers`), which the caller reads to name only those
    it is served; the limit counts every one."""
    if pg.enabled():
        return await pg_tasks.run_open_questions(org, run_ns, run_id, limit=limit)
    ch = ch or _default_client()
    return await ch.query_all(
        "SELECT task_id, title, item_set_id, kept_person, readers FROM loom.tasks FINAL "
        f"{_RUN_FILTER}"
        "WHERE status = 'blocked' AND is_deleted = 0 "
        "ORDER BY created_at, task_id LIMIT {limit:UInt32} "
        f"{_BLOOM_EXACT_OFF}",
        params={"org": org, "run_ns": run_ns, "rid": run_id, "limit": int(limit)},
    )


async def run_namespaces(
    org: str,
    run_ns: str,
    run_id: str,
    *,
    after: str = "",
    limit: int,
    ch: _CHClient | None = None,
) -> list[str]:
    """The namespaces after `after` that a run's questions wait in, at most `limit`, by
    name: its own, and each one a question asked with `to` waits in. A caller pages
    through them with the last name of a page as the next `after`. A question's namespace
    is the same in every version of its row, so the read needs no FINAL."""
    if pg.enabled():
        return await pg_tasks.run_question_namespaces(org, run_ns, run_id, after=after, limit=limit)
    ch = ch or _default_client()
    rows = await ch.query_all(
        "SELECT DISTINCT namespace FROM loom.tasks "
        f"{_RUN_FILTER}"
        "WHERE namespace > {after:String} "
        "ORDER BY namespace LIMIT {limit:UInt32}",
        params={"org": org, "run_ns": run_ns, "rid": run_id, "after": after, "limit": int(limit)},
    )
    return [str(r["namespace"]) for r in rows]


async def for_run(
    org: str,
    run_ns: str,
    run_id: str,
    *,
    nss: Sequence[str],
    limit: int = 50,
    left: LeftOut = NONE_LEFT_OUT,
    ch: _CHClient | None = None,
) -> list[TaskRow]:
    """Every question a run asked that waits in a namespace of `nss` and that `left`
    keeps, newest first, with the person it is for. `nss` binds in as many parameters as
    it needs (`one_of`)."""
    if pg.enabled():
        return await pg_tasks.run_questions(org, run_ns, run_id, nss=nss, limit=limit, left=left)
    ch = ch or _default_client()
    waits_in, nss_params = one_of("namespace", list(nss), "nss")
    params: dict[str, Any] = {
        "org": org,
        "run_ns": run_ns,
        "rid": run_id,
        "limit": int(limit),
        **nss_params,
    }
    left_cond = per_item_candidates(left, params, prefix=" AND ")
    return cast(
        "list[TaskRow]",
        await ch.query_all(
            f"SELECT {TASK_COLS}, q_addressed_to FROM loom.tasks FINAL "
            f"{_RUN_FILTER}"
            f"AND {waits_in} "
            f"WHERE is_deleted = 0{left_cond} "
            "ORDER BY created_at DESC, task_id LIMIT {limit:UInt32} "
            f"{_BLOOM_EXACT_OFF}",
            params=params,
        ),
    )


async def open_counts_by_run(
    org: str,
    run_ids: Sequence[str],
    *,
    left: LeftOut = NONE_LEFT_OUT,
    concurrency: int = 1,
    ch: _CHClient | None = None,
) -> list[OpenCountRow]:
    """The open questions `left` keeps of the runs `run_ids` names, one row per asking run,
    namespace the questions wait in (a question asked with `to` waits in its inbox owner's
    namespace) and item set of the labelled ones: how many, when the oldest was asked, and
    that question's id and inbox, ties broken by id. A run of the same id in another
    namespace answers rows too, so a caller matches each row by `(run_ns, rid)`. The ids
    are bound a slice at a time, and the grouping holds the run id, so a slice never
    splits a run's count."""
    if pg.enabled():
        return await pg_tasks.open_questions_by_run(org, run_ids, left=left)
    params: dict[str, Any] = {"org": org, "run_ids": sorted(set(run_ids))}
    left_cond = per_item_candidates(left, params, prefix=" AND ")
    return cast(
        "list[OpenCountRow]",
        await query_all_sliced(
            ch or _default_client(),
            "SELECT q_run_namespace AS run_ns, q_run_id AS rid, namespace, "
            f"{_LINE_SET}, count() AS n, min(created_at) AS oldest, "
            "argMin((toString(task_id), inbox), (created_at, task_id)) AS oldest_q "
            "FROM loom.tasks FINAL "
            "PREWHERE org = {org:String} AND inbox LIKE 'questions-%' AND kind = 'question' "
            "AND q_run_id IN {run_ids:Array(String)} "
            f"WHERE status = 'blocked' AND is_deleted = 0{left_cond} "
            "GROUP BY run_ns, rid, namespace, line_set "
            f"LIMIT {OPEN_COUNT_ROWS} "
            f"{_BLOOM_EXACT_OFF}",
            params,
            "run_ids",
            concurrency=concurrency,
        ),
    )


async def open_for_namespace(
    org: str,
    ns: str,
    me: Sequence[str],
    *,
    limit: int,
    left: LeftOut = NONE_LEFT_OUT,
    ch: _CHClient | None = None,
) -> list[OpenQuestionRow]:
    """The open questions `left` keeps of a namespace for `me` (the caller's principal
    spellings) or for anyone, oldest first, at most `limit`, with their line; no title and
    no brief. A caller that counts them reads one row past its cap: the length is the
    count, a floor past it."""
    if pg.enabled():
        return await pg_tasks.namespace_open_questions(org, ns, me, limit=limit, left=left)
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": ns,
        "nss": [ns],
        "me": list(me),
        "limit": int(limit),
    }
    left_cond = per_item_candidates(left, params, prefix=" AND ")
    return cast(
        "list[OpenQuestionRow]",
        await ch.query_all(
            "SELECT task_id, inbox, from_agent, q_addressed_to AS addressed, created_at, "
            "item_set_id, kept_person "
            "FROM loom.tasks FINAL "
            f"PREWHERE org = {{org:String}} AND {_OWNED_INBOXES} AND kind = 'question' "
            "AND namespace = {ns:String} "
            "WHERE status = 'blocked' AND is_deleted = 0 "
            "AND (q_addressed_to = '' OR has({me:Array(String)}, q_addressed_to))"
            f"{left_cond} "
            "ORDER BY created_at, task_id LIMIT {limit:UInt32}",
            params=params,
        ),
    )


async def question_line_sets(
    org: str, nss: Sequence[str], *, ch: _CHClient | None = None
) -> list[int]:
    """The item sets of the open labelled questions of the namespaces `nss`, at most
    `LINE_SETS_MAX` + 1: a count leaves out those its caller's check refuses."""
    if not nss:
        return []
    if pg.enabled():
        return await pg_tasks.question_line_sets(org, nss)
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"SELECT DISTINCT item_set_id FROM loom.tasks FINAL {_OPEN_IN} "
        "AND item_set_id != 0 AND kept_person = '' LIMIT {limit:UInt32}",
        params={"org": org, "nss": list(nss), "limit": LINE_SETS_MAX + 1},
    )
    return [int(r["item_set_id"]) for r in rows]


async def question_counts(
    org: str,
    nss: Sequence[str],
    me: Sequence[str],
    *,
    left: LeftOut = NONE_LEFT_OUT,
    ch: _CHClient | None = None,
) -> list[QuestionCountRow]:
    """Open questions `left` keeps per namespace, inbox and whether they are for `me` or
    anyone."""
    if not nss:
        return []
    if pg.enabled():
        return await pg_tasks.question_counts(org, nss, me, limit=COUNT_ROWS, left=left)
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "nss": list(nss), "me": list(me), "limit": COUNT_ROWS}
    left_cond = per_item_candidates(left, params, prefix=" AND ")
    return cast(
        "list[QuestionCountRow]",
        await ch.query_all(
            "SELECT namespace, inbox, "
            "(q_addressed_to = '' OR has({me:Array(String)}, q_addressed_to)) AS for_me, "
            "count() AS n, min(created_at) AS oldest "
            f"FROM loom.tasks FINAL {_OPEN_IN}{left_cond} "
            "GROUP BY namespace, inbox, for_me "
            "ORDER BY namespace, inbox, for_me LIMIT {limit:UInt32}",
            params=params,
        ),
    )
