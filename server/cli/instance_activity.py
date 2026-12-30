"""Selective ClickHouse transfer of plain turns and pending work.

An import opens its own threads and inboxes. Ownership, webhooks, leases,
saved messages and restricted work stay on the source. A task belongs to
its inbox's namespace, regardless of where it was posted from.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from server.cli.instance_bundle import BundleError, BundleWriter, TransferRefused
from server.core import pg
from server.core.ch import decision_settings, sequential_reads
from server.core.ch_stream import stream_rows
from server.core.hashing import sha256_text
from server.knowledge.api.models_conversations import ConversationImportInput
from server.knowledge.domain import turn_liveness
from server.settings import settings
from server.tasks.api.models_task import InboxRegisterInput, TaskCreateInput

if TYPE_CHECKING:
    from server.cli.instance_import import _Run
    from server.cli.instance_plan import NsDecision

# Turn and task restrictions have no equivalent on a plain import. Select only
# ordinary namespace content, never personal copies, restricted audiences or runs.
_TURNS = (
    "SELECT org, namespace, agent, thread_id, msg_id, role, content, ts, tokens "
    "FROM loom.conversations WHERE org = {org:String} AND namespace = {ns:String} "
    f"AND {turn_liveness.stamp_sql()} "
    "AND user_id IN ('', '-') AND NOT is_saved AND run_id IN ('', '-') "
    "AND empty(derived_from_run) AND label_set_id = 0 AND empty(input_namespaces) "
    "AND empty(reach_removed) AND notEmpty(msg_id) AND notEmpty(thread_id) "
    "AND ({days:UInt32} = 0 OR ts > now() - toIntervalDay({days:UInt32})) "
    "ORDER BY agent, thread_id, ts, msg_id"
)
_TODOS = (
    "SELECT org, namespace, inbox, task_id, kind, title, brief, priority, disclosure, "
    "not_before, deadline FROM loom.tasks FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND is_deleted = 0 "
    "AND kind = 'todo' AND status = 'todo' AND parent_task_id IS NULL AND fence = 0 "
    "AND attempt = 0 AND empty(owner) AND lease_until IS NULL AND defer_count = 0 "
    "AND item_set_id = 0 AND empty(kept_person) AND empty(readers) "
    "AND inbox IN (SELECT inbox FROM loom.task_inboxes FINAL WHERE org = {org:String} "
    "AND owner_namespace = {ns:String} AND is_deleted = 0) ORDER BY inbox, task_id"
)


async def export_activity(
    w: BundleWriter, ch: Any, content: dict[str, list[str]], left: dict[str, Any]
) -> None:
    from server.knowledge.app.conversations import (
        _conversation_retention_days,
        namespace_recording_enabled,
    )

    exported: Counter[tuple[str, str, str]] = Counter()
    with w.section("turns") as turns, w.section("todos") as todos:
        for org, names in content.items():
            for ns in names:
                params = {"org": org, "ns": ns}
                if await namespace_recording_enabled(org, ns):
                    days = await _conversation_retention_days(org, ns)
                    async for turn in stream_rows(
                        ch, _TURNS, {**params, "days": days}, settings=decision_settings()
                    ):
                        turns.write(turn)
                        exported[org, ns, "conversations"] += 1
                async for task in stream_rows(ch, _TODOS, params, settings=decision_settings()):
                    todos.write(task)
                    exported[org, ns, "tasks"] += 1
    for item in left["rows"]:
        taken = exported[item["org"], item["namespace"], item["kind"]]
        if taken:
            item["n"] = int(item["n"]) - taken
            if item["n"] < 0:
                raise TransferRefused("activity changed during export. Stop writes and retry")
    left["rows"] = [item for item in left["rows"] if item["n"]]


def _name(source: str, d: NsDecision, *parts: str) -> str:
    """The same destination on a retry, distinct even across two namespace maps."""
    scope = [source, d.target_org, d.target, *parts]
    return "import-" + sha256_text(json.dumps(scope))[:32]


def _turn(source: str, d: NsDecision, row: dict[str, Any]) -> ConversationImportInput:
    if not row["msg_id"] or not row["thread_id"] or not row["ts"]:
        raise BundleError("an imported turn needs a thread, message id and timestamp")
    return ConversationImportInput(
        org=d.target_org,
        namespace=d.target,
        agent=row["agent"],
        thread_id=_name(source, d, row["thread_id"]),
        msg_id=row["msg_id"],
        role=row["role"],
        content=row["content"],
        tokens=row["tokens"],
        ts=row["ts"],
    )


def _todo(source: str, d: NsDecision, row: dict[str, Any]) -> TaskCreateInput:
    if row["kind"] != "todo" or not row["task_id"] or not row["inbox"]:
        raise BundleError("an imported task must be a todo with an inbox and id")
    return TaskCreateInput(
        org=d.target_org,
        namespace=d.target,
        agent="instance-import",
        inbox=_name(source, d, row["inbox"]),
        kind="todo",
        title=row["title"],
        brief=json.loads(row["brief"]),
        priority=row["priority"],
        disclosure=row["disclosure"],
        not_before=row["not_before"],
        deadline=row["deadline"],
        origin="instance.import",
        idempotency_key=_name(source, d, row["inbox"], row["task_id"]),
    )


async def _inbox(ch: Any, task: TaskCreateInput, *, dry: bool) -> None:
    """Never edit an existing inbox or send imported work to a webhook."""
    from server.tasks.app.inboxes import handle_inbox_register

    expected = InboxRegisterInput(
        org=task.org, namespace=task.namespace, inbox=task.inbox, owner_agent=task.agent
    )
    found = await ch.query_all(
        "SELECT owner_namespace, owner_agent, is_deleted, webhook_url, posters, accept_disclosure "
        "FROM loom.task_inboxes FINAL WHERE org = {org:String} AND inbox = {inbox:String}",
        params={"org": task.org, "inbox": task.inbox},
        settings=decision_settings(),
    )
    if found:
        held = found[0]
        if (
            held["is_deleted"]
            or held["owner_namespace"] != task.namespace
            or held["owner_agent"] != task.agent
            or held["webhook_url"]
            or held["posters"]
            or set(held["accept_disclosure"]) != set(expected.accept_disclosure)
        ):
            raise TransferRefused(f"inbox {task.inbox} is unavailable for imported tasks")
    elif not dry:
        await handle_inbox_register(expected)


async def transfer(run: _Run, *, dry: bool) -> None:
    """Validate the same inputs on the dry run. Write with the regular idempotent handlers."""
    from server.cli.instance_import import _for, carried
    from server.knowledge.app.conversations import handle_conversation_import
    from server.tasks.app.transitions import handle_task_create

    if pg.enabled() or settings.storage != "clickhouse":
        raise TransferRefused("activity requires ClickHouse alone")
    content = carried(run.bundle)
    selected = {(d.source_org, d.source): d for d in run.plan.namespaces if d.action != "skip"}
    checked: set[tuple[str, str]] = set()
    for section in ("turns", "todos"):
        async for row in run.bundle.arecords(section):
            pair = (str(row.get("org", "")), str(row.get("namespace", "")))
            if pair not in content:
                raise BundleError("activity outside the selected namespaces")
            d = selected.get(pair) if dry else run.by_source.get(pair)
            if d is None:
                continue
            source = run.key(*pair)
            if dry and (d.target, source) in run.targets[d.target_org].done:
                continue
            try:
                with _for(d), sequential_reads():
                    if section == "turns":
                        turn = _turn(source, d, row)
                        if not dry:
                            result = await handle_conversation_import(turn)
                            run.count(d, "turns_" + (result.reason or "imported"))
                    else:
                        task = _todo(source, d, row)
                        if (task.org, task.inbox) not in checked:
                            await _inbox(run.ch, task, dry=dry)
                            checked.add((task.org, task.inbox))
                        if not dry:
                            posted = await handle_task_create(task)
                            run.count(d, "tasks_created" if posted.created else "tasks_held")
            except (ValidationError, KeyError, TypeError, json.JSONDecodeError) as exc:
                raise BundleError(f"invalid {section} record in the activity bundle") from exc
