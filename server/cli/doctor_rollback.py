"""`loom doctor --rollback-to <schema version>`: whether a rollback to the build at that
schema version is safe while labelled state or bot writers exist.

Below the release that writes labels (`label_scope.LABEL_MIGRATION`) a build stores a
bot's write without the label its reads call for, so the check refuses while a bot wrote
within the quiet period, and names every registered writer bot with the commands that
pause and restore it. Below the release that reads them
(`label_scope.LABEL_READER_MIGRATION`) a build would serve labelled rows to every reader of
the target, so it also refuses while a shadow row, a row with removal entries or a
namespace default label exists. Below the release that checks a label's per-item entries
(`label_scope.PER_ITEM_LABEL_MIGRATION`) a build would serve a row whose label carries
items to every reader its other entries admit, and below the release that keeps them on
every write over such a row (`label_scope.PER_ITEM_WRITE_MIGRATION`) a build's revision,
consolidation, declassification or copy of the row would store a version without them,
served to every reader of the target; so the check refuses while a shadow row's label set
carries items, and under the Postgres memory authority while any label set carries
items. Below the release that records per-item reads
(`label_scope.PER_ITEM_MIGRATION`) a build's document purge leaves the item reads of a
purged document, and under the Postgres memory authority its erasures and retention sweep
leave every item read, so the check warns while any exists; that build also refuses the
tokens of a bot that keeps contexts apart, so the check names each such bot with the
commands that restore it. Every line reads ClickHouse with the deployment's credentials,
except the label sets, the item reads and the bots that keep contexts apart, which it
reads from Postgres under that memory authority; none needs a running server
(docs/operations/upgrades.md). Below the release that stores a task or run board line with
its items (`label_scope.LINE_PER_ITEM_MIGRATION`) a build would serve a line's text to every
reader of its inbox or run board, so the check refuses while a task, a task event or a run
board row carries a line with items, read from Postgres too for the tasks it holds under
its memory authority. Below the release that reads a question's line and readers
(`label_scope.QUESTION_READERS_MIGRATION`) a build would serve a question asked or answered
after a per-item read to every reader of its inbox, so the check refuses while a question
or its event carries a line with items or readers, or a question holds an answer its row's
line does not cover.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from server.cli.doctor import FAIL, PASS, WARN, _doctor_ch_query, _doctor_pg_read
from server.core import instances, naming, pg, set_ids
from server.core.ch import sequential_reads
from server.core.label_scope import (
    LABEL_MIGRATION,
    LABEL_READER_MIGRATION,
    LABELLED_TABLES,
    LINE_PER_ITEM_MIGRATION,
    PER_ITEM_LABEL_MIGRATION,
    PER_ITEM_MIGRATION,
    PER_ITEM_WRITE_MIGRATION,
    QUESTION_READERS_MIGRATION,
)
from server.settings import settings
from server.tasks.domain.questions import ANSWER_SET

Line = tuple[str, str, str]
Query = Callable[[str, dict[str, Any]], list[dict[str, Any]]]

# Names a line prints before it says how many more there are.
NAMES_SHOWN = 20

# Active registered bots that hold writer or admin on a namespace.
_REGISTERED_WRITERS = """
SELECT org, name, ns_roles, companion_writer, declares_derivation, isolates_contexts
FROM loom.machine_identities FINAL
WHERE active = 1 AND arrayExists(r -> r.2 IN ('writer', 'admin'), ns_roles)
ORDER BY org, name
LIMIT 100"""

# Active registered bots that keep contexts apart, a flag their tokens carry.
_ISOLATING_BOTS = """
SELECT org, name, ns_roles, companion_writer, declares_derivation, isolates_contexts
FROM loom.machine_identities FINAL
WHERE active = 1 AND isolates_contexts = 1
ORDER BY org, name
LIMIT 100"""
# The same, in the Postgres twin.
_PG_ISOLATING_BOTS = (
    "SELECT org, name, ns_roles, companion_writer, declares_derivation, isolates_contexts "
    "FROM loom.machine_identities WHERE active AND isolates_contexts ORDER BY org, name "
    "LIMIT 100"
)

# Writers under the bot rule, from the request ledger.
_LEDGER_WRITERS = """
SELECT org, subject AS writer, toUnixTimestamp64Milli(max(ts)) AS last_ms
FROM loom.agent_events
WHERE ts >= now64(3) - toIntervalSecond({window:UInt32})
  AND success AND args['writer_rule'] = 'bot'
GROUP BY org, subject
ORDER BY last_ms DESC
LIMIT 100"""

# Writers under the bot rule, from the audit rows of the writes that compute a label,
# which the ledger's private-namespace rule never drops: a point write's, a bulk write's
# (its own, and one per entry written alone), a source upload's and a copy's. Grouped by
# the `actor` column: the alias is `writer`.
_AUDIT_WRITERS = """
SELECT org, actor AS writer, toUnixTimestamp64Milli(max(ts)) AS last_ms
FROM loom.audit_log
WHERE event_type IN ('memory.set', 'memory.bulk_set', 'memory.import', 'knowledge.upsert',
                     'knowledge.bulk_add', 'knowledge.source.worker.put', 'memory.copy_to',
                     'memory.cross_promote')
  AND ts >= now64(3) - toIntervalSecond({window:UInt32})
  AND JSONExtractString(subject, 'writer_rule') = 'bot'
GROUP BY org, actor
ORDER BY last_ms DESC
LIMIT 100"""

# The shadow rows and the rows with removal entries of one labelled table: row metadata
# alone, never a content column.
_LABELLED_STATE = """
SELECT countIf(endsWith(namespace, {suffix:String})) AS shadow_rows,
       countIf(notEmpty(reach_removed)) AS reach_removed_rows
FROM {table}"""

_DEFAULT_LABELS = """
SELECT count() AS n FROM loom.namespace_label_settings FINAL WHERE notEmpty(default_label)"""

# The label sets that carry items. A label's items take part in its id, so the id alone
# tells a row that carries them.
_ITEM_LABEL_SETS = "SELECT DISTINCT label_set_id FROM loom.label_sets WHERE item_set_id != 0"
# Whether a label set carries items, in the Postgres twin.
_PG_ITEM_LABEL_SET = "SELECT 1 FROM loom.label_sets WHERE item_set_id != 0 LIMIT 1"

# Whether a per-item read is held: each names a person who read and a document read.
_ITEM_READS = "SELECT 1 FROM loom.run_reads WHERE kind = 'item' AND expires_at > now() LIMIT 1"
# The same, in the Postgres twin.
_PG_ITEM_READS = "SELECT 1 FROM loom.run_read_items LIMIT 1"

# Whether a task, a task event or a run board row carries a line with items: row metadata
# alone. Any version counts, since an older build would serve the text of each.
_TASK_LINES = """
SELECT (SELECT count() FROM loom.tasks WHERE item_set_id != 0)
     + (SELECT count() FROM loom.task_events WHERE item_set_id != 0)
     + (SELECT count() FROM loom.run_state WHERE item_set_id != 0) AS n"""
# The same for the tasks the Postgres twin holds.
_PG_TASK_LINE = "SELECT 1 FROM loom.tasks WHERE item_set_id <> 0 LIMIT 1"

# An answer whose line the row does not take (kept for another identity than its
# question's, or carrying items its question does not) leaves the question's own line on
# the row and names its item set in the outcome; a quote in an answer's text is escaped in
# the JSON, so only the key matches.
_HELD_ANSWER = f'"{ANSWER_SET}":'
# Whether a question or a question's event carries a line with items or readers, or a
# question holds an answer whose line its row does not take: any version.
_QUESTION_LINES = f"""
SELECT (SELECT count() FROM loom.tasks
        WHERE kind = 'question'
          AND (item_set_id != 0 OR notEmpty(readers)
               OR position(outcome, '{_HELD_ANSWER}') > 0))
     + (SELECT count() FROM loom.task_events
        WHERE inbox LIKE 'questions-%' AND (item_set_id != 0 OR notEmpty(readers))) AS n"""
# The same for the questions the Postgres twin holds: a row with readers carries items.
_PG_QUESTION_LINE = (
    "SELECT 1 FROM loom.tasks WHERE kind = 'question' "
    f"AND (item_set_id <> 0 OR strpos(outcome, '{_HELD_ANSWER}') > 0) LIMIT 1"
)

# The shadow rows of one labelled table by label set: row metadata alone.
_SHADOW_ROWS_BY_SET = """
SELECT label_set_id, count() AS n
FROM {table}
WHERE endsWith(namespace, {suffix:String})
GROUP BY label_set_id"""


def _names(names: Sequence[str]) -> str:
    """`names` joined, at most NAMES_SHOWN of them, then how many more."""
    shown = ", ".join(names[:NAMES_SHOWN])
    more = len(names) - NAMES_SHOWN
    return f"{shown} and {more} more" if more > 0 else shown


def _recreate(bot: dict[str, Any]) -> str:
    """The `loom bot create` command that restores `bot` after the roll-forward: its
    namespace roles and the label flags its writes were stored under, as the registry
    row holds them. The trust flags are its own (`loom bot list` prints them)."""
    parts = [f"loom bot create --name {bot['name']} --org {bot['org']}"]
    parts += [f"--namespace-role {ns}={role}" for ns, role in bot.get("ns_roles") or ()]
    if bot.get("companion_writer"):
        parts.append(f"--companion-writer {bot['companion_writer']}")
    if int(bot.get("declares_derivation") or 0):
        parts.append("--declares-derivation")
    if int(bot.get("isolates_contexts") or 0):
        parts.append("--isolates-contexts")
    parts.append("--replace")
    return " ".join(parts)


def _target_line(target_schema: int) -> Line:
    current = instances.schema_version()
    if target_schema > current:
        return (
            "rollback_target",
            FAIL,
            f"schema version {target_schema} is above this build's {current}: not a "
            "rollback; run the check on the build you roll back from",
        )
    return (
        "rollback_target",
        PASS,
        f"rolling back to schema version {target_schema} from {current}; labels are read "
        f"from migration {LABEL_READER_MIGRATION} and written from {LABEL_MIGRATION}",
    )


def _writers(query: Query, window_s: int) -> dict[tuple[str, str], int]:
    """Each bot-rule writer seen within `window_s`, by (org, writer): its last write,
    in milliseconds, from the ledger and the audit rows together."""
    seen: dict[tuple[str, str], int] = {}
    for sql in (_LEDGER_WRITERS, _AUDIT_WRITERS):
        for row in query(sql, {"window": window_s}):
            key = (str(row["org"]), str(row["writer"]))
            seen[key] = max(seen.get(key, 0), int(row["last_ms"]))
    return seen


def _writer_lines(query: Query, *, quiet_s: int, window_s: int, now_ms: int) -> list[Line]:
    try:
        seen = _writers(query, window_s)
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return [("rollback_bot_writers", FAIL, f"could not read the bot writers: {e}")]
    recent = sorted(
        (w for (_org, w), last in seen.items() if now_ms - last <= quiet_s * 1000),
    )
    earlier = sorted(
        {w for (_org, w), last in seen.items() if now_ms - last > quiet_s * 1000} - set(recent)
    )
    if recent:
        out = [
            (
                "rollback_bot_writers",
                FAIL,
                f"{len(recent)} bot writer(s) wrote in the last {quiet_s} seconds: "
                f"{_names(recent)}. Stop each one's writing jobs, wait {quiet_s} seconds, "
                "then run this check again.",
            )
        ]
    else:
        out = [("rollback_bot_writers", PASS, f"no bot writer wrote in the last {quiet_s} seconds")]
    if earlier:
        out.append(
            (
                "rollback_recent_writers",
                WARN,
                f"{len(earlier)} bot writer(s) wrote in the last {window_s} seconds; keep "
                f"their jobs stopped until the rollback is done: {_names(earlier)}",
            )
        )
    return out


def _registered_line(query: Query) -> Line:
    try:
        bots = query(_REGISTERED_WRITERS, {})
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_registered_writers", WARN, f"could not read the registered bots: {e}")
    if not bots:
        return ("rollback_registered_writers", PASS, "no registered bot can write")
    each = [
        f"{b['name']}: stop the jobs that use it, or `loom bot disable --name {b['name']}`, "
        "which revokes its tokens; after the roll-forward re-create it with "
        f"`{_recreate(b)}` plus the trust flags it was made with (`loom bot list` prints "
        "them), and its jobs mint new tokens from their proofs"
        for b in bots[:NAMES_SHOWN]
    ]
    more = len(bots) - NAMES_SHOWN
    tail = f"; and {more} more" if more > 0 else ""
    return (
        "rollback_registered_writers",
        WARN,
        f"{len(bots)} registered bot(s) can write; a bot that writes during the rollback "
        f"stores its write without its label. {'; '.join(each)}{tail}",
    )


def _label_state_line(query: Query) -> Line:
    shadow = removed = defaults = 0
    try:
        for table in sorted(LABELLED_TABLES):
            row = query(
                _LABELLED_STATE.replace("{table}", table), {"suffix": naming.SHADOW_SUFFIX}
            )[0]
            shadow += int(row["shadow_rows"])
            removed += int(row["reach_removed_rows"])
        defaults = int(query(_DEFAULT_LABELS, {})[0]["n"])
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_label_state", FAIL, f"could not read the labelled state: {e}")
    if shadow or removed or defaults:
        return (
            "rollback_label_state",
            FAIL,
            f"{shadow} shadow row(s), {removed} row(s) with removal entries and {defaults} "
            f"namespace default label(s) exist; a build below migration "
            f"{LABEL_READER_MIGRATION} would serve them to every reader of the namespace. "
            "Declassify or erase the labelled state first, or roll forward instead.",
        )
    return ("rollback_label_state", PASS, "no labelled state")


def _pg_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """`sql` on the Postgres twin, where the label sets and the item reads live under its
    authority."""

    async def read(conn: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in await conn.fetch(sql)]

    return _doctor_pg_read(read)


def _per_item_rows(query: Query) -> int:
    """The shadow rows whose label set carries items, both read on ClickHouse: an item set
    no row names any more holds no rollback back."""
    carrying = {set_ids.u64(int(r["label_set_id"])) for r in query(_ITEM_LABEL_SETS, {})}
    rows = 0
    if carrying:
        for table in sorted(LABELLED_TABLES):
            by_set = query(
                _SHADOW_ROWS_BY_SET.replace("{table}", table), {"suffix": naming.SHADOW_SUFFIX}
            )
            rows += sum(
                int(r["n"]) for r in by_set if set_ids.u64(int(r["label_set_id"])) in carrying
            )
    return rows


def _per_item_line(query: Query, pg_query: Query | None, target_schema: int) -> Line:
    """FAIL while a shadow row's label set carries items, for a target below
    `PER_ITEM_WRITE_MIGRATION`: below `PER_ITEM_LABEL_MIGRATION` it serves such a row by
    namespace alone, above it its writes over such a row drop the items. Under the
    Postgres memory authority (`pg_query`) ClickHouse may not yet hold a row Postgres
    committed, so the line FAILs while any label set carries items."""
    try:
        if pg_query is None:
            rows = _per_item_rows(query)
            found = f"{rows} shadow row(s) carry per-item entries" if rows else ""
        elif pg_query(_PG_ITEM_LABEL_SET, {}):
            found = "label sets carry per-item entries, and the rows that carry them"
        else:
            found = ""
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_per_item_rows", FAIL, f"could not read the per-item labels: {e}")
    if not found:
        return ("rollback_per_item_rows", PASS, "no row carries per-item entries")
    if target_schema < PER_ITEM_LABEL_MIGRATION:
        risk = (
            f"an older build would serve by namespace alone; a build below migration "
            f"{PER_ITEM_LABEL_MIGRATION} runs no item's check"
        )
    else:
        risk = (
            f"an older build's writes over those rows would drop; a build below migration "
            f"{PER_ITEM_WRITE_MIGRATION} stores a revision, consolidation, declassification "
            "or copy of such a row for every reader of its target"
        )
    return (
        "rollback_per_item_rows",
        FAIL,
        f"{found} {risk}. Erase those rows first, or roll forward instead.",
    )


def _task_lines_line(query: Query, pg_query: Query | None) -> Line:
    """FAIL while a task, a task event or a run board row carries a line with items: a
    build below `LINE_PER_ITEM_MIGRATION` reads no line, so it serves a kept line's text and
    a labelled one to every reader. Under the Postgres memory authority (`pg_query`) the
    tasks are read there as well, since ClickHouse may not yet hold a row Postgres
    committed."""
    try:
        rows = int(query(_TASK_LINES, {})[0]["n"])
        held = rows > 0 or (pg_query is not None and bool(pg_query(_PG_TASK_LINE, {})))
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_task_lines", FAIL, f"could not read the task lines: {e}")
    if not held:
        return ("rollback_task_lines", PASS, "no task or run board line carries items")
    return (
        "rollback_task_lines",
        FAIL,
        "task or run board lines carry per-item entries, and a build below migration "
        f"{LINE_PER_ITEM_MIGRATION} serves their text to every reader of the inbox or run "
        "board. Erase those tasks and runs first, or roll forward instead.",
    )


def _question_lines_line(query: Query, pg_query: Query | None) -> Line:
    """FAIL while a question or its event carries a line with items or readers, or a
    question holds an answer whose line its row does not take: a build below
    `QUESTION_READERS_MIGRATION` reads a question with no check of its line, readers or
    answer, so it serves them to every reader of its inbox. Under the Postgres memory
    authority (`pg_query`) the questions are read there as well."""
    try:
        rows = int(query(_QUESTION_LINES, {})[0]["n"])
        held = rows > 0 or (pg_query is not None and bool(pg_query(_PG_QUESTION_LINE, {})))
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_question_lines", FAIL, f"could not read the question lines: {e}")
    if not held:
        return ("rollback_question_lines", PASS, "no question carries items or readers")
    return (
        "rollback_question_lines",
        FAIL,
        "questions carry per-item entries or readers, and a build below migration "
        f"{QUESTION_READERS_MIGRATION} serves them to every reader of their inbox. Erase "
        "those questions first, or roll forward instead.",
    )


def _item_reads_line(query: Query, pg_query: Query | None) -> Line:
    """WARN while per-item reads are held. An older build's document purge leaves those of
    a purged document, which ClickHouse drops once they expire; under the Postgres memory
    authority (`pg_query`) that build neither erases nor sweeps any, so they stay until a
    roll-forward or a manual delete."""
    try:
        held = pg_query(_PG_ITEM_READS, {}) if pg_query is not None else query(_ITEM_READS, {})
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_per_item_reads", WARN, f"could not read the per-item reads: {e}")
    if not held:
        return ("rollback_per_item_reads", PASS, "no per-item read is held")
    if pg_query is None:
        days = int(settings.run_reads_retention_days)
        detail = (
            f"per-item reads are held, and a build below migration {PER_ITEM_MIGRATION} "
            "purges a document without deleting its item reads. Those it leaves keep the "
            "people and document addresses they name until they expire, "
            f"run_reads_retention_days ({days} days) after their last read."
        )
    else:
        detail = (
            "per-item reads are held in loom.run_read_items, which a build below migration "
            f"{PER_ITEM_MIGRATION} never erases or expires: none of its erasure steps, org "
            "deletion, document purge or retention sweep reads that table. They keep the "
            "people and document addresses they name until the deployment rolls forward to "
            f"migration {PER_ITEM_MIGRATION} or later; once no process of this build serves, "
            "DELETE FROM loom.run_read_items removes them."
        )
    return ("rollback_per_item_reads", WARN, detail)


def _isolating_line(query: Query, pg_query: Query | None) -> Line:
    """WARN while an active bot keeps contexts apart: the tokens this build mints for it
    carry the flag, which an older build cannot read, so it refuses them until they
    expire. Read from Postgres under its memory authority (`pg_query`), which holds the
    bots there."""
    try:
        bots = (
            pg_query(_PG_ISOLATING_BOTS, {}) if pg_query is not None else query(_ISOLATING_BOTS, {})
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_isolating_bots", WARN, f"could not read the bots' context flag: {e}")
    if not bots:
        return ("rollback_isolating_bots", PASS, "no bot keeps contexts apart")
    each = [f"{b['name']}: `{_recreate(b)}`" for b in bots[:NAMES_SHOWN]]
    more = len(bots) - NAMES_SHOWN
    tail = f"; and {more} more" if more > 0 else ""
    return (
        "rollback_isolating_bots",
        WARN,
        f"{len(bots)} bot(s) keep contexts apart; the tokens this build minted for them carry "
        f"the flag, which a build below migration {PER_ITEM_MIGRATION} refuses (503 "
        "bot_flags_pending) until they expire. On the older build, restart each one's jobs "
        "so they mint new tokens from their proofs, which carry no flag, or re-create the "
        "bot there with `loom bot create --replace`, which ends its earlier tokens. After "
        "the roll-forward, where `loom bot list` no longer shows the flag, re-create it with "
        "the flag, plus the trust flags it was made with: "
        f"{'; '.join(each)}{tail}",
    )


def rollback_checks(
    target_schema: int,
    *,
    quiet_s: int = 600,
    window_s: int = 86_400,
    query: Query | None = None,
    pg_query: Query | None = None,
    now_ms: int | None = None,
) -> list[Line]:
    """The `rollback_*` doctor lines for a rollback to a build at `target_schema`. Each
    statement reads with sequential consistency; a line whose read fails FAILs (the
    registered bots', the per-item reads' and the context flag's WARNs say they could not
    read them), so the check never passes on an unread store. `query` and `now_ms` stand
    in for ClickHouse and the clock in tests, `pg_query` for Postgres under its
    authority."""
    import time

    run: Query = query or (lambda sql, params: _doctor_ch_query(settings, sql, params))
    pg_read = (pg_query or _pg_rows) if pg.enabled() else None
    now = int(time.time() * 1000) if now_ms is None else now_ms
    lines = [_target_line(target_schema)]
    if lines[0][1] == FAIL or target_schema >= QUESTION_READERS_MIGRATION:
        return lines
    with sequential_reads():
        if target_schema < LABEL_MIGRATION:
            lines += _writer_lines(run, quiet_s=quiet_s, window_s=window_s, now_ms=now)
            lines.append(_registered_line(run))
        if target_schema < LABEL_READER_MIGRATION:
            lines.append(_label_state_line(run))
        if target_schema < PER_ITEM_WRITE_MIGRATION:
            lines.append(_per_item_line(run, pg_read, target_schema))
        if target_schema < PER_ITEM_MIGRATION:
            lines.append(_item_reads_line(run, pg_read))
            lines.append(_isolating_line(run, pg_read))
        if target_schema < LINE_PER_ITEM_MIGRATION:
            lines.append(_task_lines_line(run, pg_read))
        # Below every target: a build that reads task lines serves a question whatever its
        # readers, and an answer whose line its row does not take leaves none on a
        # question asked with no line, so only the outcome's `answer_set` shows it.
        lines.append(_question_lines_line(run, pg_read))
    return lines
