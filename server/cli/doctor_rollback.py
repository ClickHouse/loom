"""`loom doctor --rollback-to <schema version>`: whether a rollback to the build at that
schema version is safe while labelled state or bot writers exist.

Below the release that reads a working-memory block under its namespace's derived shadow
(`label_scope.LABELLED_BLOCKS_MIGRATION`) a build reads a block under its namespace alone,
so the check refuses while a block is stored in a shadow, and names the blocks. Below the
release that writes labels (`label_scope.WRITE_LABELS_MIGRATION`) a build stores a bot's
write without the label its reads call for, so the check also refuses while a bot wrote
within the quiet period, and names every registered writer bot with the commands that
pause and restore it. Below the release that reads them
(`label_scope.LABEL_READER_MIGRATION`) a build would serve labelled rows to every reader of
the target, so it also refuses while a shadow row, a row with removal entries or a
namespace default label exists. Below the release whose derived rows carry removals
(`label_scope.DERIVED_LABEL_MIGRATION`) a build reads those rows with no label condition,
so the check refuses while a thread title, a link, a facet or a derivation record carries
removals. Below the release that checks a label's per-item entries
(`label_scope.PER_ITEM_LABEL_MIGRATION`) a build would serve a row whose label carries
items to every reader its other entries admit, and below the release that keeps them on
every write over such a row (`label_scope.PER_ITEM_WRITE_MIGRATION`) a build's revision,
consolidation, declassification or copy of the row would store a version without them,
served to every reader of the target; so the check refuses while a shadow row's label set
carries items, and under the Postgres memory authority while any label set carries
items. Below the release that leaves a person's kept version beside the shared version
of its key (`label_scope.KEPT_SIDES_MIGRATION`) a build reads such a kept version as its
key's other version and removes it with its next write or delete of the shared one, so
the check refuses while a kept version in a shadow stands beside a live row of its target
under the same row key, and under the Postgres memory authority while any label set holds
a kept entry. Below the release that records per-item reads
(`label_scope.PER_ITEM_MIGRATION`) a build's document purge leaves the item reads of a
purged document, and under the Postgres memory authority its erasures and retention sweep
leave every item read, so the check warns while any exists; that build also refuses the
tokens of a bot that keeps contexts apart, so the check names each such bot with the
command that restores it. Below the release that stores a task or run line with its
items (`label_scope.LINE_PER_ITEM_MIGRATION`) a build would serve a line's text to every
reader of its inbox or run, so the check refuses while a task, a task event, a run, a run
intent, a run board row or a run check carries a line with items, and under the Postgres
authority while a task or an unsent task event does. Below the release that reads a
question's line and readers (`label_scope.QUESTION_READERS_MIGRATION`) a build would
serve a question asked or answered after a per-item read to every reader of its inbox, so
the check refuses while a question or its event carries a line with items or readers, or
a question holds an answer its row's line does not cover. Below the release whose link
target checks carry removals (`link_checks.LINK_CHECK_LABELS_MIGRATION`) a build that has
the table (`link_checks.LINK_CHECKS_MIGRATION`) rewrites a check row without them and its
unresolved report counts links some admins may not see, so the check refuses while a
check row carries a removal; a rollback to a build without the table truncates it
instead. Below the release that reads a source's disclosure option
(`source_controls.DISCLOSURE_MIGRATION`) a build rewrites a source's controls without it,
which reads back as the default once the deployment rolls forward, so the check refuses
while a registered source turned disclosure off. Below the release that holds a
conversation turn drawn from per-item reads in its thread's derived shadow
(`label_scope.TURN_PER_ITEM_MIGRATION`) a build would fold such a turn into a compaction
summary every reader of the thread reads, and leave it behind when its session is
deleted, so the check refuses while a turn carries a label set. Below the release that
erases the turns a capture drawn from per-item reads stores with its facts in a derived
shadow (`label_scope.CAPTURE_TURNS_MIGRATION`) a build's session and person erasures
leave those turns behind and pass their census, so the check refuses while an evidence
row or a capture's raw-turn chunk is stored in a shadow. Below the release that erases the
chunks an evidence import stores with no user in a derived shadow
(`label_scope.IMPORT_CHUNKS_MIGRATION`) a build's user erasure leaves such a chunk whose
parent row lies in the target, and its links, and passes its census, and it names a chunk
with no user in the target by every link at its session and index, so one a removal hides
names and holds the one beside it; the check refuses while an imported chunk with no user
is stored under a label, in a shadow or in the target with a removal. Below the release
whose change request asks carry the label of what their agent read
(`change_requests.LABEL_MIGRATION`) a build shows an ask's text to every reader of its
memory and accepts it under the deciding person's label alone, so the check refuses while
any change request, waiting or decided, holds an ask whose label names a namespace, a
removal or an item, which a decision does not clear. Every line reads with
the deployment's credentials:
ClickHouse, and the registered bots, the memory and document rows not yet delivered to
ClickHouse, the working-memory blocks, the thread heads, the label sets, the item reads,
the tasks, the unsent task events and the source registry from Postgres under the Postgres
authority, which holds them there. It needs no running server
(docs/operations/upgrades.md).
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from server.auth.machines import TOKEN_TTL
from server.cli.doctor import (
    _DOCTOR_PG_STATEMENT_S,
    FAIL,
    PASS,
    WARN,
    _doctor_ch_query,
    _doctor_pg_read,
)
from server.core import instances, naming, pg, set_ids
from server.core.ch import decision_reads, sequential_reads
from server.core.label_scope import (
    CAPTURE_TURNS_MIGRATION,
    CARRYING_DERIVED,
    DERIVED_LABEL_MIGRATION,
    IMPORT_CHUNKS_MIGRATION,
    KEPT_SIDES_MIGRATION,
    KEPT_SUFFIX,
    LABEL_READER_MIGRATION,
    LABELLED_BLOCKS_MIGRATION,
    LABELLED_TABLES,
    LINE_PER_ITEM_MIGRATION,
    LINE_TABLES,
    PER_ITEM_LABEL_MIGRATION,
    PER_ITEM_MIGRATION,
    PER_ITEM_WRITE_MIGRATION,
    PERSON_ENTRY_PREFIX,
    QUESTION_READERS_MIGRATION,
    TURN_PER_ITEM_MIGRATION,
    WRITE_LABELS_MIGRATION,
)
from server.knowledge.domain.item_links import ENDS_TABLE
from server.knowledge.domain.link_checks import LINK_CHECK_LABELS_MIGRATION, LINK_CHECKS_MIGRATION
from server.knowledge.domain.source_controls import DISCLOSURE_MIGRATION
from server.memory.domain.change_requests import LABEL_MIGRATION as CHANGE_LABELS_MIGRATION
from server.memory.domain.provenance import OKF_TRACE_PREFIX
from server.memory.domain.set_chunk_session import CAPTURE_SOURCE
from server.memory.domain.trust import subject_of
from server.memory.store import change_requests
from server.memory.store.pg_memory import MEMORY_ROW
from server.settings import settings
from server.tasks.domain.questions import ANSWER_SET

Line = tuple[str, str, str]
Query = Callable[[str, dict[str, Any]], list[dict[str, Any]]]
Bots = Callable[[], list[dict[str, Any]]]

# Names a line prints before it says how many more there are.
NAMES_SHOWN = 20
# Each release the check covers, by its migration, with what holds from it: the target line
# names them all, and the upgrade guide's rollback section names the same migrations.
RELEASES: tuple[tuple[int, str], ...] = (
    (LABEL_READER_MIGRATION, "labels are read"),
    (WRITE_LABELS_MIGRATION, "labels are written"),
    (LABELLED_BLOCKS_MIGRATION, "working-memory blocks are read in a shadow"),
    (DERIVED_LABEL_MIGRATION, "derived rows carry removals"),
    (PER_ITEM_LABEL_MIGRATION, "a label's per-item entries are checked"),
    (PER_ITEM_MIGRATION, "per-item reads are recorded"),
    (PER_ITEM_WRITE_MIGRATION, "writes keep a row's per-item entries"),
    (LINE_PER_ITEM_MIGRATION, "task and run board lines carry items"),
    (QUESTION_READERS_MIGRATION, "a question's line and readers are read"),
    (LINK_CHECK_LABELS_MIGRATION, "link target checks carry removals"),
    (KEPT_SIDES_MIGRATION, "a person's kept version stays beside its key's shared version"),
    (DISCLOSURE_MIGRATION, "a source's disclosure option is read"),
    (TURN_PER_ITEM_MIGRATION, "conversation turns carry items"),
    (CAPTURE_TURNS_MIGRATION, "a capture's turns are stored with its facts"),
    (IMPORT_CHUNKS_MIGRATION, "an import's chunks are stored with no user in a shadow"),
    (CHANGE_LABELS_MIGRATION, "a change request's ask carries its agent's label"),
)
# The flags' help and the upgrade guide state these defaults.
QUIET_S = 600  # not a setting: `--quiet-s` sets each run's value
WINDOW_S = 86_400  # not a setting: `--writers-window-s` sets each run's value
# Rows a statement reads; `total` counts them all. A writer read takes the newest first, so
# a writer inside the quiet period is always read and no refusal depends on this bound: a
# count past it says "at least".
_READ_MAX = 100  # not a setting: one statement's bound; the lines name NAMES_SHOWN at most

# The `loom bot create` options a registry row's columns restore, each with the value the
# command takes when it is left out: (column, option, default). A row stores the default
# of `acting_for` as ''.
_CREATE_OPTIONS: tuple[tuple[str, str, str | int], ...] = (
    ("issuer", "--issuer", ""),
    ("audience", "--audience", ""),
    ("jwks_uri", "--jwks-uri", ""),
    ("max_token_s", "--max-token-age", 3600),
    ("agent_claim", "--agent-claim", ""),
    ("max_agents", "--max-agents", 1000),
    ("max_access_token_s", "--max-access-token-ttl", TOKEN_TTL),
    ("acting_for", "--acting-for", "attribution"),
    ("delegation", "--delegation", ""),
    ("companion_writer", "--companion-writer", ""),
)
# The registry columns `_recreate` prints a bot's settings from: never its key.
_SETTINGS = ", ".join(
    [
        *(column for column, _option, _default in _CREATE_OPTIONS),
        "claims",
        "redirect_uris",
        "reads_as",
        "audience_groups",
        "require_audience",
        "isolates_contexts",
    ]
)
# What `_recreate`'s command needs beside it for a bot that signs in with a key.
_KEY_FILE = " plus `--public-key` and its public key file"

# Active registered bots that can write: a platform admin, or one that holds writer or
# admin on a namespace and is neither read-only (every role held at viewer) nor
# grants-only (refused every call but a grant change). `total` counts every one past the
# limit.
_REGISTERED_WRITERS = f"""
SELECT org, name, ns_roles, platform_admin, declares_derivation, {_SETTINGS},
       public_keys != '' AS has_key, count() OVER () AS total
FROM loom.machine_identities FINAL
WHERE active = 1 AND read_only = 0 AND grants_only = 0
  AND (platform_admin = 1 OR arrayExists(r -> r.2 IN ('writer', 'admin'), ns_roles))
ORDER BY org, name
LIMIT {_READ_MAX}"""

# The same bots where the Postgres authority holds them; `ns_roles` is a JSON array of
# [namespace, role] pairs and `claims` a JSON object.
_REGISTERED_WRITERS_PG = f"""
SELECT org, name, ns_roles, platform_admin, declares_derivation, {_SETTINGS},
       public_keys <> '' AS has_key, count(*) OVER () AS total
FROM loom.machine_identities
WHERE active AND NOT read_only AND NOT grants_only AND (platform_admin OR EXISTS (
    SELECT 1 FROM jsonb_array_elements(ns_roles) r WHERE r->>1 IN ('writer', 'admin')))
ORDER BY org, name
LIMIT {_READ_MAX}"""

# Active registered bots that keep contexts apart, a flag their tokens carry, with what
# `_recreate` restores. `total` counts every one past the limit.
_ISOLATING_BOTS = f"""
SELECT org, name, ns_roles, platform_admin, declares_derivation, {_SETTINGS},
       public_keys != '' AS has_key, count() OVER () AS total
FROM loom.machine_identities FINAL
WHERE active = 1 AND isolates_contexts = 1
ORDER BY org, name
LIMIT {_READ_MAX}"""
# The same, in the Postgres twin.
_PG_ISOLATING_BOTS = f"""
SELECT org, name, ns_roles, platform_admin, declares_derivation, {_SETTINGS},
       public_keys <> '' AS has_key, count(*) OVER () AS total
FROM loom.machine_identities
WHERE active AND isolates_contexts
ORDER BY org, name
LIMIT {_READ_MAX}"""

# Writers under the bot rule, from the request ledger. Each writer's age is ClickHouse's
# own reading of its clock, so a skewed operator clock never makes a writer read as quiet.
_LEDGER_WRITERS = f"""
SELECT org, subject AS writer,
       toUnixTimestamp64Milli(now64(3)) - toUnixTimestamp64Milli(max(ts)) AS age_ms
FROM loom.agent_events
WHERE ts >= now64(3) - toIntervalSecond({{window:UInt32}})
  AND success AND args['writer_rule'] = 'bot'
GROUP BY org, subject
ORDER BY age_ms
LIMIT {_READ_MAX}"""

# Writers under the bot rule, from the audit rows of the writes that compute a label,
# which the ledger's private-namespace rule never drops: a point write's, a bulk write's
# (its own, and one per entry written alone), a source upload's or batch's and a copy's.
# Grouped by the `actor` column, the writer's subject with its kind's prefix
# (`principals.actor_for`): the alias is `writer`.
_AUDIT_WRITERS = f"""
SELECT org, actor AS writer,
       toUnixTimestamp64Milli(now64(3)) - toUnixTimestamp64Milli(max(ts)) AS age_ms
FROM loom.audit_log
WHERE event_type IN ('memory.set', 'memory.bulk_set', 'memory.import', 'knowledge.upsert',
                     'knowledge.bulk_add', 'knowledge.source.worker.put',
                     'knowledge.source.worker.put_batch', 'memory.copy_to',
                     'memory.cross_promote')
  AND ts >= now64(3) - toIntervalSecond({{window:UInt32}})
  AND JSONExtractString(subject, 'writer_rule') = 'bot'
GROUP BY org, actor
ORDER BY age_ms
LIMIT {_READ_MAX}"""

# The shadow rows and the rows with removal entries of one labelled table: row metadata
# alone, never a content column.
_LABELLED_STATE = """
SELECT countIf(endsWith(namespace, {suffix:String})) AS shadow_rows,
       countIf(notEmpty(reach_removed)) AS reach_removed_rows
FROM {table}"""

# The same counts over the rows the Postgres memory authority committed that ClickHouse may
# not hold: each memory revision whose `loom.memory` row a delivery still owes, from the
# journal row it points at, each document delivery not yet published, which holds its own
# copy of the row, and every working-memory block, which ClickHouse never receives. One
# pass over each: the delivery queues hold only what is still owed, not every head. Row
# metadata alone; the suffix, a constant, is written into the statement.
_PG_SHADOW = f"right(namespace, {len(naming.SHADOW_SUFFIX)}) = '{naming.SHADOW_SUFFIX}'"
_PG_REMOVED = "coalesce({row}->'reach_removed', '[]'::jsonb) <> '[]'::jsonb"
_PG_LABELLED_STATE = f"""
SELECT count(*) FILTER (WHERE {_PG_SHADOW}) AS shadow_rows,
       count(*) FILTER (WHERE removed) AS reach_removed_rows
FROM (
    SELECT d.namespace, {_PG_REMOVED.format(row="(j.payload->'row')")} AS removed
    FROM loom.memory_deliveries d
    JOIN loom.memory_journal j
      ON (j.org, j.namespace, j.seq, j.committed_at)
       = (d.org, d.namespace, d.seq, d.committed_at)
    WHERE NOT d.settled AND d.targets & {MEMORY_ROW} <> 0
    UNION ALL
    SELECT namespace, {_PG_REMOVED.format(row="row")}
    FROM loom.knowledge_deliveries WHERE NOT settled
    UNION ALL
    SELECT namespace, cardinality(reach_removed) > 0 FROM loom.working_memory
) owed"""

_DEFAULT_LABELS = """
SELECT count() AS n FROM loom.namespace_label_settings FINAL WHERE notEmpty(default_label)"""

# The rows of one derived table whose newest version carries removals: row metadata alone.
_DERIVED_STATE = """
SELECT countIf(notEmpty(reach_removed)) AS reach_removed_rows FROM {table} FINAL"""
# The derived tables the line counts: the link ends are the links again, by end, written by
# their view, so each link is counted once, in `item_links`. A mark episode carries removals
# only in a derived shadow, and no build below the derived release reads a shadow
# document's episodes, so the line leaves `document_marks` out.
_DERIVED_COUNTED = tuple(sorted(CARRYING_DERIVED - {ENDS_TABLE, "loom.document_marks"}))

# Whether a link target check carries a removal, its link's or its target holders': row
# metadata alone.
_CHECK_REMOVALS = """
SELECT count() AS n FROM (SELECT 1 FROM loom.link_target_checks
WHERE notEmpty(reach_removed) OR notEmpty(holder_removed) LIMIT 1)"""

# The identity `working_memory.delete` addresses a block by, in the order a line names it.
_BLOCK_IDENTITY = ("org", "namespace", "agent", "user_id", "session_id", "run_id", "block_key")
_BLOCK_COLUMNS = ", ".join(_BLOCK_IDENTITY)

# The live working-memory blocks stored in a derived shadow, by identity alone, never their
# content: each key's newest row under that name, unless a tombstone. `total` counts every
# one past the limit.
_SHADOW_BLOCKS = f"""
SELECT {_BLOCK_COLUMNS}, count() OVER () AS total
FROM loom.working_memory FINAL
WHERE endsWith(namespace, {{suffix:String}}) AND tombstoned_at IS NULL
ORDER BY {_BLOCK_COLUMNS}
LIMIT {_READ_MAX}"""

# The same blocks where the Postgres authority holds them, one row per live block.
_SHADOW_BLOCKS_PG = f"""
SELECT {_BLOCK_COLUMNS}, count(*) OVER () AS total
FROM loom.working_memory
WHERE right(namespace, length($1)) = $1
ORDER BY {_BLOCK_COLUMNS}
LIMIT {_READ_MAX}"""

# The label sets that carry items. A label's items take part in its id, so the id alone
# tells a row that carries them.
_ITEM_LABEL_SETS = "SELECT DISTINCT label_set_id FROM loom.label_sets WHERE item_set_id != 0"
# Whether a label set carries items, in the Postgres twin.
_PG_ITEM_LABEL_SET = "SELECT 1 FROM loom.label_sets WHERE item_set_id != 0 LIMIT 1"

# Whether a per-item read is held: each names a person who read and a document read.
_ITEM_READS = "SELECT 1 FROM loom.run_reads WHERE kind = 'item' AND expires_at > now() LIMIT 1"
# The same, in the Postgres twin.
_PG_ITEM_READS = "SELECT 1 FROM loom.run_read_items LIMIT 1"

# Whether a table whose rows carry a task or run line (`LINE_TABLES`, read in this order)
# holds one with items: row metadata alone. No index holds `item_set_id`, so the read stops
# at the first row with a line and otherwise scans the column. Any version counts, since
# an older build would serve the text of each.
_LINE_TABLES = tuple(sorted(LINE_TABLES))
_TASK_LINE = "SELECT 1 FROM {table} WHERE item_set_id != 0 LIMIT 1"
# A conversation turn stored with a label set: only one drawn from per-item reads is.
_LABELLED_TURN = "SELECT 1 FROM loom.conversations WHERE label_set_id != 0 LIMIT 1"
# A capture's turn stored in a derived shadow, an evidence row or a raw-turn chunk: only a
# capture drawn from per-item reads stores them there, beside the facts it stores apart. A
# long value's chunks there carry its key's source.
_SHADOW_TURNS = (
    f"SELECT 1 FROM loom.memory_evidence WHERE {naming.shadow_name_sql()} LIMIT 1 UNION ALL "
    f"SELECT 1 FROM loom.memory_chunks WHERE {naming.shadow_name_sql()}"
    f" AND startsWith(source_url, '{CAPTURE_SOURCE}') LIMIT 1"
)
# An imported chunk stored with no user under a label: in a derived shadow, or in the
# target with a removal. Only a labelled evidence import stores one, under the source an
# import stores (`okf_evidence.imported_trace`).
_LABELLED_IMPORTS = (
    "SELECT 1 FROM loom.memory_chunks"
    f" WHERE ({naming.shadow_name_sql()} OR notEmpty(reach_removed)) AND user_id = '-'"
    f" AND startsWith(source_url, '{OKF_TRACE_PREFIX}') LIMIT 1"
)
# Whether a change request, waiting or decided, holds an ask whose label names a namespace,
# a removal or an item: row metadata alone. Both memory authorities keep the requests in
# ClickHouse.
_LABELLED_ASKS = (
    f"SELECT 1 FROM loom.memory_change_requests FINAL WHERE {change_requests.LABELLED_ASK} LIMIT 1"
)
# The same for the tasks the Postgres twin holds, and for the events its outbox has not
# sent yet, whose line is a key of the event's JSON text (`pg_task_outbox.encode`) until
# it reaches loom.task_events. The text is matched, not cast to jsonb, which refuses the
# escaped NUL a note may hold.
_PG_TASK_LINES = (
    "SELECT 1 FROM loom.tasks WHERE item_set_id <> 0 LIMIT 1",
    """SELECT 1 FROM loom.task_outbox WHERE row ~ '"item_set_id": -?[1-9]' LIMIT 1""",
)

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

# The keyed tables a kept version stands beside the shared version of its key in, each
# with its row key past the namespace and what keeps a row live: a memory, a
# working-memory block and a document, which is one row at its address whatever its user.
_UNDELETED = "tombstoned_at IS NULL"
_KEPT_SIDES = (
    ("loom.memory", "agent, user_id, session_id, memory_key", _UNDELETED),
    ("loom.working_memory", "agent, user_id, session_id, run_id, block_key", _UNDELETED),
    ("loom.documents", "source_uri", "superseded_at IS NULL"),
)
# The live rows of one of those tables that a live kept version in its namespace's shadow
# stands beside under the same row key: row metadata alone.
_KEPT_BESIDE = """
SELECT count() AS n
FROM {table} FINAL
WHERE {live} AND (org, namespace, {keys}) IN (
    SELECT org, substring(namespace, 1, length(namespace) - length({suffix:String})), {keys}
    FROM {table} FINAL
    WHERE {live} AND endsWith(namespace, {suffix:String})
      AND arrayExists(e -> startsWith(e, {person:String}) AND endsWith(e, {kept:String}),
                      input_namespaces))"""
# Whether a label set holds a kept entry, in the Postgres twin.
_PG_KEPT_LABEL_SET = f"""
SELECT 1 FROM loom.label_sets
WHERE EXISTS (
    SELECT 1 FROM unnest(input_namespaces) e WHERE e LIKE '{PERSON_ENTRY_PREFIX}%{KEPT_SUFFIX}')
LIMIT 1"""

# The sources whose disclosure option is `off`, of a registration still active: a row of a
# removed source holds nothing back, since every build reads it as the default for a
# source registered again under its name, which takes a new id.
_DISCLOSURE_OFF = """
SELECT count() AS n FROM loom.knowledge_source_controls FINAL
WHERE disclosure = 'off' AND (org, namespace, source_name, source_id) IN (
    SELECT org, namespace, name, source_id FROM loom.knowledge_sources FINAL WHERE active)"""
# Under the Postgres memory authority, which holds the registry: the controls rows that
# turn disclosure off, then those of their registrations still active there.
_DISCLOSURE_OFF_ROWS = """
SELECT org, namespace, source_name, toString(source_id) AS source_id
FROM loom.knowledge_source_controls FINAL WHERE disclosure = 'off'"""
_PG_ACTIVE_SOURCES = (
    "SELECT org, namespace, name AS source_name, source_id::text AS source_id "
    "FROM loom.knowledge_sources WHERE active AND source_id::text = ANY($1::text[])"
)

# The shadow rows of one labelled table by label set: row metadata alone.
_SHADOW_ROWS_BY_SET = """
SELECT label_set_id, count() AS n
FROM {table}
WHERE endsWith(namespace, {suffix:String})
GROUP BY label_set_id"""


def _names(names: Sequence[str], total: int = 0) -> str:
    """`names` joined, at most NAMES_SHOWN of them, then how many more of `total`, or of
    `names` when they are more."""
    shown = ", ".join(names[:NAMES_SHOWN])
    more = max(total, len(names)) - min(len(names), NAMES_SHOWN)
    return f"{shown} and {more} more" if more > 0 else shown


def _recreate(bot: dict[str, Any]) -> str:
    """The `loom bot create` command that restores `bot` after the roll-forward: every
    setting its registry row holds away from the command's default, so the bot comes back
    with the roles, CI trust, token limits, flags, identity labels and audience groups it
    was made with, and the label flags its writes were stored under, and a replace over
    its saved row drops none of them (`bot_flags.dropped`). Its public key is a file the
    registry does not hold."""
    q = shlex.quote
    parts = ["loom bot create", f"--name {q(bot['name'])}", f"--org {q(bot['org'])}"]
    parts += [f"--namespace-role {q(f'{ns}={role}')}" for ns, role in bot.get("ns_roles") or ()]
    if bot.get("platform_admin"):
        parts.append("--platform-admin")
    for column, option, default in _CREATE_OPTIONS:
        value = bot.get(column) or default
        if str(value) != str(default):
            parts.append(f"{option} {q(str(value))}")
    parts += [f"--claim {q(f'{k}={v}')}" for k, v in sorted((bot.get("claims") or {}).items())]
    parts += [f"--redirect-uri {q(uri)}" for uri in bot.get("redirect_uris") or ()]
    parts += [f"--reads-as {q(label)}" for label in bot.get("reads_as") or ()]
    parts += [f"--audience-groups {q(group)}" for group in bot.get("audience_groups") or ()]
    if bot.get("require_audience"):
        parts.append("--require-audience")
    if int(bot.get("declares_derivation") or 0):
        parts.append("--declares-derivation")
    if int(bot.get("isolates_contexts") or 0):
        parts.append("--isolates-contexts")
    parts.append("--replace")
    return " ".join(parts)


def _registered_bots(query: Query) -> list[dict[str, Any]]:
    """The registered bots that can write, from the store that holds the registry: Postgres
    under the Postgres authority, whose ClickHouse table holds only the copy taken at its
    upgrade, else ClickHouse."""
    if not pg.enabled():
        return query(_REGISTERED_WRITERS, {})
    return _pg_bots(_doctor_pg_read(lambda conn: conn.fetch(_REGISTERED_WRITERS_PG)))


def _pg_bots(rows: Iterable[Any]) -> list[dict[str, Any]]:
    """Registry rows read from Postgres, their JSON columns decoded."""
    out = [dict(r) for r in rows]
    for bot in out:
        for column in ("ns_roles", "claims"):
            if isinstance(bot.get(column), str):  # a jsonb read without a codec
                bot[column] = json.loads(bot[column])
    return out


def _target_line(target_schema: int) -> Line:
    current = instances.schema_version()
    if target_schema > current:
        return (
            "rollback_target",
            FAIL,
            f"schema version {target_schema} is above this build's {current}: not a "
            "rollback; run the check on the build you roll back from",
        )
    *rest, last = [f"{what} from migration {m}" for m, what in RELEASES]
    return (
        "rollback_target",
        PASS,
        f"rolling back to schema version {target_schema} from {current}; "
        f"{', '.join(rest)}, and {last}",
    )


def _writers(query: Query, window_s: int) -> tuple[dict[tuple[str, str], int], int | None]:
    """Each bot-rule writer seen within `window_s`, by (org, subject): the age of its last
    write in milliseconds, from the ledger and the audit rows together. The ledger names
    the token's subject and an audit row its actor, the same subject prefixed by its kind,
    so a writer seen in both is one writer. Second, when a read stopped at `_READ_MAX`
    rows, the age of the oldest writer it read: it reads the newest first, so every writer
    younger than that was read, and a count of older ones is a lower bound (None when
    every read was whole)."""
    seen: dict[tuple[str, str], int] = {}
    cut_at: int | None = None
    for sql, prefixed in ((_LEDGER_WRITERS, False), (_AUDIT_WRITERS, True)):
        rows = query(sql, {"window": window_s})
        for row in rows:
            writer = str(row["writer"])
            key = (str(row["org"]), (subject_of(writer) or writer) if prefixed else writer)
            age = int(row["age_ms"])
            seen[key] = min(seen.get(key, age), age)
        if len(rows) >= _READ_MAX:
            oldest = max(int(row["age_ms"]) for row in rows)
            cut_at = oldest if cut_at is None else min(cut_at, oldest)
    return seen, cut_at


def _count(names: Sequence[str], cut: bool) -> str:
    """How many `names` there are; at least that many when a read was `cut`."""
    return f"at least {len(names)}" if cut else str(len(names))


def _writer_lines(query: Query, *, quiet_s: int, window_s: int) -> list[Line]:
    # Read back as far as the quiet period too, so a writer inside it is never missed.
    window_s = max(window_s, quiet_s)
    try:
        seen, cut_at = _writers(query, window_s)
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return [("rollback_bot_writers", FAIL, f"could not read the bot writers: {e}")]
    quiet_ms = quiet_s * 1000
    recent = sorted({w for (_org, w), age in seen.items() if age <= quiet_ms})
    earlier = sorted({w for (_org, w), age in seen.items() if age > quiet_ms} - set(recent))
    if recent:
        out = [
            (
                "rollback_bot_writers",
                FAIL,
                f"{_count(recent, cut_at is not None and cut_at <= quiet_ms)} bot writer(s) "
                f"wrote in the last {quiet_s} seconds: {_names(recent)}. Stop each one's "
                f"writing jobs, wait {quiet_s} seconds, then run this check again.",
            )
        ]
    else:
        out = [("rollback_bot_writers", PASS, f"no bot writer wrote in the last {quiet_s} seconds")]
    if earlier:
        out.append(
            (
                "rollback_recent_writers",
                WARN,
                f"{_count(earlier, cut_at is not None)} bot writer(s) wrote in the last "
                f"{window_s} seconds; keep their jobs stopped until the rollback is done: "
                f"{_names(earlier)}",
            )
        )
    return out


def _registered_line(bots_of: Bots) -> Line:
    try:
        bots = bots_of()
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return (
            "rollback_registered_writers",
            WARN,
            f"could not read the registered bots, so none is listed: {e}",
        )
    if not bots:
        return ("rollback_registered_writers", PASS, "no registered bot can write")
    each = [
        f"{b['name']}: stop the jobs that use it, or `loom bot disable --name {b['name']}`, "
        "which revokes its tokens; after the roll-forward re-create it with "
        f"`{_recreate(b)}`{_KEY_FILE if b.get('has_key') else ''}, and its jobs mint new "
        "tokens from their proofs"
        for b in bots[:NAMES_SHOWN]
    ]
    total = max(int(bots[0].get("total") or 0), len(bots))
    more = total - len(each)
    tail = f"; and {more} more (`loom bot list` names them)" if more > 0 else ""
    return (
        "rollback_registered_writers",
        WARN,
        f"{total} registered bot(s) can write; a bot that writes during the rollback "
        f"stores its write without its label. {'; '.join(each)}{tail}",
    )


def _label_state_line(query: Query, pg_query: Query | None) -> Line:
    """FAIL while a shadow row, a row with removal entries or a namespace default label
    exists. Under the Postgres memory authority (`pg_query`) the rows Postgres holds that
    ClickHouse may not are counted too (`_PG_LABELLED_STATE`), and first: a delivery owes
    its row until ClickHouse acknowledged it, so a row delivered between the two reads is
    counted by the ClickHouse one."""
    shadow = removed = defaults = pg_shadow = pg_removed = 0
    try:
        if pg_query is not None:
            row = pg_query(_PG_LABELLED_STATE, {})[0]
            pg_shadow, pg_removed = int(row["shadow_rows"]), int(row["reach_removed_rows"])
        for table in sorted(LABELLED_TABLES):
            row = query(
                _LABELLED_STATE.replace("{table}", table), {"suffix": naming.SHADOW_SUFFIX}
            )[0]
            shadow += int(row["shadow_rows"])
            removed += int(row["reach_removed_rows"])
        defaults = int(query(_DEFAULT_LABELS, {})[0]["n"])
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_label_state", FAIL, f"could not read the labelled state: {e}")
    if shadow or removed or defaults or pg_shadow or pg_removed:
        held = (
            f", and Postgres holds {pg_shadow} shadow row(s) and {pg_removed} row(s) with "
            "removal entries ClickHouse may lack"
            if pg_query is not None
            else ""
        )
        return (
            "rollback_label_state",
            FAIL,
            f"{shadow} shadow row(s), {removed} row(s) with removal entries and {defaults} "
            f"namespace default label(s) exist{held}; a build below migration "
            f"{LABEL_READER_MIGRATION} would serve them to every reader of the namespace. "
            "Declassify or erase the labelled state first, or roll forward instead.",
        )
    return ("rollback_label_state", PASS, "no labelled state")


def _shadow_blocks(query: Query) -> list[dict[str, Any]]:
    """The live working-memory blocks stored in a derived shadow, from the store that holds
    working memory: Postgres under the Postgres authority, else ClickHouse."""
    if not pg.enabled():
        return query(_SHADOW_BLOCKS, {"suffix": naming.SHADOW_SUFFIX})
    rows = _doctor_pg_read(lambda conn: conn.fetch(_SHADOW_BLOCKS_PG, naming.SHADOW_SUFFIX))
    return [dict(r) for r in rows]


def _labelled_blocks_line(query: Query) -> Line:
    try:
        blocks = _shadow_blocks(query)
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_labelled_blocks", FAIL, f"could not read the working-memory blocks: {e}")
    if not blocks:
        return ("rollback_labelled_blocks", PASS, "no working-memory block is stored in a shadow")
    names = [
        "/".join(
            naming.target_of(str(b[c])) if c == "namespace" else str(b[c]) for c in _BLOCK_IDENTITY
        )
        for b in blocks
    ]
    total = max(int(blocks[0].get("total") or 0), len(blocks))
    return (
        "rollback_labelled_blocks",
        FAIL,
        f"{total} working-memory block(s) are stored in a derived shadow, which a build below "
        f"migration {LABELLED_BLOCKS_MIGRATION} does not read, and its next write to one "
        f"drops the block's earlier text, each named {'/'.join(_BLOCK_IDENTITY)}: "
        f"{_names(names, total)}. Roll forward instead, or delete those blocks first "
        "(`working_memory.delete` with each name's fields after its org).",
    )


def _derived_state_line(query: Query, heads: Callable[[], int] | None) -> Line:
    rows = held = 0
    try:
        for table in _DERIVED_COUNTED:
            row = query(_DERIVED_STATE.replace("{table}", table), {})[0]
            rows += int(row["reach_removed_rows"])
        held = heads() if heads is not None else 0
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_derived_state", FAIL, f"could not read the derived rows: {e}")
    if rows or held:
        return (
            "rollback_derived_state",
            FAIL,
            f"{rows} derived row(s) and {held} Postgres thread head(s) carry removals (a "
            "thread title, a link, a facet or a derivation record); a build below migration "
            f"{DERIVED_LABEL_MIGRATION} would serve them to every reader of the namespace. "
            "Title those threads again with conversation.update, which stores a title with "
            "no removals, declassify or erase the documents the other rows came from, or "
            "roll forward instead.",
        )
    return ("rollback_derived_state", PASS, "no derived row carries removals")


def _check_removals_line(query: Query) -> Line:
    """FAIL while a link target check carries a removal: an older build rewrites the row
    without it, and its unresolved report counts the link for every admin."""
    try:
        found = int(query(_CHECK_REMOVALS, {})[0]["n"])
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_link_check_labels", FAIL, f"could not read the link target checks: {e}")
    if not found:
        return ("rollback_link_check_labels", PASS, "no link target check carries removals")
    return (
        "rollback_link_check_labels",
        FAIL,
        "Link target checks carry removals. A build below migration "
        f"{LINK_CHECK_LABELS_MIGRATION} rewrites them without, and its unresolved report "
        "would count links some admins may not see. Roll forward instead.",
    )


def _pg_reads(statement_s: float) -> Query:
    """The doctor's read of the Postgres twin, where the label sets, the item reads, the
    bots, the rows not yet delivered and the source registry live under its authority, each
    statement waited for `statement_s` seconds, with `params`' values as its `$n`
    arguments, in order."""

    def rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        async def read(conn: Any) -> list[dict[str, Any]]:
            return [dict(r) for r in await conn.fetch(sql, *params.values())]

        return _doctor_pg_read(read, statement_s=statement_s)

    return rows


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
            f" an older build would serve by namespace alone; a build below migration "
            f"{PER_ITEM_LABEL_MIGRATION} runs no item's check"
        )
    else:
        risk = (
            f"; an older build drops those entries when it writes over such a row: a build "
            f"below migration {PER_ITEM_WRITE_MIGRATION} stores a revision, consolidation, "
            "declassification or copy of it for every reader of its target"
        )
    return (
        "rollback_per_item_rows",
        FAIL,
        f"{found}{risk}. Erase those rows first, or roll forward instead.",
    )


def _kept_beside(table: str, keys: str, live: str) -> str:
    """`_KEPT_BESIDE` over one of `_KEPT_SIDES`."""
    return _KEPT_BESIDE.replace("{table}", table).replace("{keys}", keys).replace("{live}", live)


def _kept_sides_line(query: Query, pg_query: Query | None) -> Line:
    """FAIL while a live kept version in a shadow stands beside a live row of its target
    under the same row key, for a target below `KEPT_SIDES_MIGRATION`: that build reads the
    kept version as its key's other version, and its next write or delete of the shared
    one removes it. Under the Postgres memory authority (`pg_query`) ClickHouse may not yet
    hold a row Postgres committed, so the line FAILs while any label set holds a kept
    entry."""
    params = {"suffix": naming.SHADOW_SUFFIX, "person": PERSON_ENTRY_PREFIX, "kept": KEPT_SUFFIX}
    try:
        if pg_query is None:
            rows = sum(int(query(_kept_beside(*side), params)[0]["n"]) for side in _KEPT_SIDES)
            found = f"{rows} kept version(s) stand beside the shared version of their key"
            held = rows > 0
        else:
            found = "label sets hold kept entries, so kept versions may stand beside shared ones"
            held = bool(pg_query(_PG_KEPT_LABEL_SET, {}))
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_kept_sides", FAIL, f"could not read the kept versions: {e}")
    if not held:
        return ("rollback_kept_sides", PASS, "no kept version stands beside a shared one")
    return (
        "rollback_kept_sides",
        FAIL,
        f"{found}; a build below migration {KEPT_SIDES_MIGRATION} reads each as its key's "
        "other version and removes it with its next write or delete of the shared one. "
        "Roll forward instead, or share or delete those kept versions first.",
    )


def _pg_thread_heads() -> int:
    from server.knowledge.store import pg_threads

    return _doctor_pg_read(pg_threads.removal_heads)


def _reads(timeout_s: float) -> Query:
    """The doctor's ClickHouse read, waited for `timeout_s`."""
    return lambda sql, params: _doctor_ch_query(
        settings, sql + " FORMAT JSONEachRow", params, timeout_s=timeout_s
    )


def _task_lines_line(query: Query, pg_query: Query | None) -> Line:
    """FAIL while a task, a task event, a run, a run intent, a run board row or a run check
    carries a line with items: a build below `LINE_PER_ITEM_MIGRATION` reads no line, so it
    serves a kept line's text and a labelled one to every reader. Under the Postgres memory
    authority (`pg_query`) its tasks and its outbox's unsent events are read as well, since
    ClickHouse may not yet hold a row Postgres committed."""
    try:
        held = any(query(_TASK_LINE.format(table=t), {}) for t in _LINE_TABLES) or (
            pg_query is not None and any(pg_query(sql, {}) for sql in _PG_TASK_LINES)
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_task_lines", FAIL, f"could not read the task lines: {e}")
    if not held:
        return ("rollback_task_lines", PASS, "no task or run line carries items")
    return (
        "rollback_task_lines",
        FAIL,
        "task or run lines carry per-item entries, and a build below migration "
        f"{LINE_PER_ITEM_MIGRATION} serves their text to every reader of the inbox or run. "
        "Erase those tasks and runs first, or roll forward instead.",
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


def _turns_line(query: Query) -> Line:
    """FAIL while a conversation turn carries a label set: a build below
    `TURN_PER_ITEM_MIGRATION` folds a kept or labelled turn into a compaction summary that
    every reader of its thread reads, and leaves it behind when its session is deleted."""
    try:
        held = bool(query(_LABELLED_TURN, {}))
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_conversation_turns", FAIL, f"could not read the turns: {e}")
    if not held:
        return ("rollback_conversation_turns", PASS, "no conversation turn carries items")
    return (
        "rollback_conversation_turns",
        FAIL,
        "conversation turns carry per-item entries, and a build below migration "
        f"{TURN_PER_ITEM_MIGRATION} folds them into summaries every reader of their thread "
        "reads and leaves them behind when their session is deleted. Delete those sessions "
        "first, or roll forward instead.",
    )


def _capture_turns_line(query: Query) -> Line:
    """FAIL while a capture's evidence row or raw-turn chunk is stored in a derived shadow:
    a build below `CAPTURE_TURNS_MIGRATION` erases a session's evidence rows in its target
    alone and none of its chunks, and leaves the turns stored beside a fact its person
    erasure erases, and passes its census either way. Both tables are in ClickHouse under
    either memory authority."""
    try:
        held = bool(query(_SHADOW_TURNS, {}))
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_capture_turns", FAIL, f"could not read the capture turns: {e}")
    if not held:
        return ("rollback_capture_turns", PASS, "no capture's turns are stored in a shadow")
    return (
        "rollback_capture_turns",
        FAIL,
        "a capture drawn from per-item reads stored its turns in a derived shadow, beside "
        f"the facts it stored apart, and a build below migration {CAPTURE_TURNS_MIGRATION} "
        "leaves them behind when it erases their session or one of those facts, and passes "
        "its census. Erase those sessions first, or roll forward instead.",
    )


def _import_chunks_line(query: Query) -> Line:
    """FAIL while an imported chunk is stored with no user under a label. A build below
    `IMPORT_CHUNKS_MIGRATION` matches such a chunk in a derived shadow, and its links, under
    the shadow's name alone, so its user erasure leaves one whose parent row lies in the
    target and passes its census; and it names a chunk with no user in the target by every
    link at its position, so one a removal hides from a reader names and holds the one that
    reader is served. The table is in ClickHouse under either memory authority."""
    try:
        held = bool(query(_LABELLED_IMPORTS, {}))
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_import_chunks", FAIL, f"could not read the imported chunks: {e}")
    if not held:
        return ("rollback_import_chunks", PASS, "no imported chunk with no user is labelled")
    return (
        "rollback_import_chunks",
        FAIL,
        "An evidence import stored chunks with no user under a label. A build below "
        f"migration {IMPORT_CHUNKS_MIGRATION} leaves such a chunk in a derived shadow, with "
        "its links, when it erases the user whose row of the chunk's parent key lies in the "
        "target, and names a chunk in the target by the links of one a removal hides. Roll "
        "forward instead.",
    )


def _change_asks_line(query: Query) -> Line:
    """FAIL while a change request, waiting or decided, holds an ask whose label names a
    namespace, a removal or an item: a build below `CHANGE_LABELS_MIGRATION` reads no
    ask's label, so it shows the asked text to every reader of the memory and accepts a
    waiting one under the deciding person's label alone. A decision keeps its asks, so
    only a roll-forward clears the check."""
    try:
        held = bool(query(_LABELLED_ASKS, {}))
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_change_request_labels", FAIL, f"could not read the change requests: {e}")
    if not held:
        return ("rollback_change_request_labels", PASS, "no change request ask carries a label")
    return (
        "rollback_change_request_labels",
        FAIL,
        "a change request holds an ask whose agent read a namespace, a removal or an item, "
        f"and a build below migration {CHANGE_LABELS_MIGRATION} shows its text to every "
        "reader of the memory and accepts a waiting one under the deciding person's label "
        "alone. Deciding the change keeps the ask: roll forward instead.",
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
            "people and document addresses they name until they expire, at most "
            f"run_reads_retention_days ({days} days) after their last read."
        )
    else:
        detail = (
            "per-item reads are held in loom.run_read_items, which a build below migration "
            f"{PER_ITEM_MIGRATION} never erases or expires: none of its erasure steps, org "
            "deletion, document purge or retention sweep reads that table. They keep the "
            "people and document addresses they name until the deployment rolls forward to "
            f"migration {PER_ITEM_MIGRATION} or later; once no process of this build serves, "
            "deleting every row of loom.run_read_items removes them."
        )
    return ("rollback_per_item_reads", WARN, detail)


def _isolating_line(query: Query, pg_query: Query | None) -> Line:
    """WARN while an active bot keeps contexts apart: the tokens this build mints for it
    carry the flag, which an older build cannot read, so it refuses them until they
    expire. Read from Postgres under its memory authority (`pg_query`), which holds the
    bots there."""
    try:
        if pg_query is None:
            bots = query(_ISOLATING_BOTS, {})
        else:
            bots = _pg_bots(pg_query(_PG_ISOLATING_BOTS, {}))
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_isolating_bots", WARN, f"could not read the bots' context flag: {e}")
    if not bots:
        return ("rollback_isolating_bots", PASS, "no bot keeps contexts apart")
    each = [
        f"{b['name']}: `{_recreate(b)}`{_KEY_FILE if b.get('has_key') else ''}"
        for b in bots[:NAMES_SHOWN]
    ]
    total = max(int(bots[0].get("total") or 0), len(bots))
    more = total - len(each)
    tail = f"; and {more} more (`loom bot list` names them)" if more > 0 else ""
    return (
        "rollback_isolating_bots",
        WARN,
        f"{total} bot(s) keep contexts apart; the tokens this build minted for them carry "
        f"the flag, which a build below migration {PER_ITEM_MIGRATION} refuses (503 "
        "bot_flags_pending) until they expire. On the older build, restart each one's jobs "
        "so they mint new tokens from their proofs, which carry no flag, or re-create the "
        "bot there with `loom bot create --replace`, which ends its earlier tokens. After "
        "the roll-forward, where `loom bot list` no longer shows the flag, re-create it with "
        f"the flag: {'; '.join(each)}{tail}",
    )


def _source_key(r: dict[str, Any]) -> tuple[str, str, str, str]:
    return (str(r["org"]), str(r["namespace"]), str(r["source_name"]), str(r["source_id"]))


def _disclosure_off(query: Query, pg_query: Query | None) -> int:
    """The registered sources whose disclosure option is `off`: one ClickHouse statement,
    or under the Postgres memory authority (`pg_query`) the controls rows matched against
    the registry it holds."""
    if pg_query is None:
        return int(query(_DISCLOSURE_OFF, {})[0]["n"])
    off = {_source_key(r) for r in query(_DISCLOSURE_OFF_ROWS, {})}
    if not off:
        return 0
    active = pg_query(_PG_ACTIVE_SOURCES, {"ids": sorted({key[3] for key in off})})
    return len(off & {_source_key(r) for r in active})


def _disclosure_line(query: Query, pg_query: Query | None) -> Line:
    """FAIL while a registered source's disclosure option is `off`, for a target below
    `DISCLOSURE_MIGRATION`: that build writes a source's controls without the option on any
    change to them, and the row it writes reads back as the default, which allows
    disclosure, once the deployment rolls forward."""
    try:
        off = _disclosure_off(query, pg_query)
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("rollback_disclosure_off", FAIL, f"could not read the disclosure options: {e}")
    if not off:
        return ("rollback_disclosure_off", PASS, "no source turned disclosure off")
    return (
        "rollback_disclosure_off",
        FAIL,
        f"{off} source(s) turned disclosure off; a build below migration "
        f"{DISCLOSURE_MIGRATION} writes a source's controls without that option on any change "
        "to them, and the source allows disclosure again once the deployment rolls forward. "
        "Roll forward instead.",
    )


def rollback_checks(
    target_schema: int,
    *,
    quiet_s: int = QUIET_S,
    window_s: int = WINDOW_S,
    query: Query | None = None,
    bots: Bots | None = None,
    pg_heads: Callable[[], int] | None = None,
    pg_query: Query | None = None,
) -> list[Line]:
    """The `rollback_*` doctor lines for a rollback to a build at `target_schema`. Each
    statement is a decision read with sequential consistency; a line whose read fails FAILs
    (the registered bots', the per-item reads' and the context flag's WARNs say they could
    not read them, and list none), so the check never passes on an unread store. The bot
    writers', the labelled state's (in Postgres too), the derived rows' and the link target
    checks' reads wait up to `doctor_rollback_scan_timeout_s` seconds, as does the
    working-memory blocks' read on ClickHouse, the per-item rows', the kept versions' and
    the per-item reads', the task lines', the question lines', the turns', the capture
    turns', the imported chunks' and the change requests'; the registry's reads and the
    source disclosure options' wait 10 seconds.
    `query`, `bots`, `pg_heads` (the Postgres thread heads that carry removals) and
    `pg_query` (the rows not yet delivered, the label sets, the item reads, the bots that
    keep contexts apart, the tasks, the unsent task events and the source registry under
    the Postgres authority) stand in for ClickHouse, the bot registry and Postgres in
    tests."""
    lines = [_target_line(target_schema)]
    if lines[0][1] == FAIL or target_schema >= CHANGE_LABELS_MIGRATION:
        return lines
    if pg_heads is None and pg.enabled():
        pg_heads = _pg_thread_heads
    pg_read: Query | None = None
    pg_scan: Query | None = None
    if pg.enabled():
        pg_read = pg_query or _pg_reads(_DOCTOR_PG_STATEMENT_S)
        pg_scan = pg_query or _pg_reads(settings.doctor_rollback_scan_timeout_s)
    scan: Query = query or _reads(settings.doctor_rollback_scan_timeout_s)
    registry: Query = query or _reads(10.0)
    with sequential_reads(), decision_reads():
        if target_schema < WRITE_LABELS_MIGRATION:
            lines += _writer_lines(scan, quiet_s=quiet_s, window_s=window_s)
            registered = bots or (lambda: _registered_bots(registry))
            lines.append(_registered_line(registered))
        if target_schema < LABEL_READER_MIGRATION:
            lines.append(_label_state_line(scan, pg_scan))
        if target_schema < LABELLED_BLOCKS_MIGRATION:
            lines.append(_labelled_blocks_line(scan))
        if target_schema < DERIVED_LABEL_MIGRATION:
            lines.append(_derived_state_line(scan, pg_heads))
        if target_schema < PER_ITEM_WRITE_MIGRATION:
            lines.append(_per_item_line(scan, pg_read, target_schema))
        if target_schema < KEPT_SIDES_MIGRATION:
            lines.append(_kept_sides_line(scan, pg_read))
        if target_schema < PER_ITEM_MIGRATION:
            lines.append(_item_reads_line(scan, pg_read))
            lines.append(_isolating_line(registry, pg_read))
        if target_schema < LINE_PER_ITEM_MIGRATION:
            lines.append(_task_lines_line(scan, pg_read))
        # Below the question release, whether or not the target reads task lines: a build
        # that reads them serves a question whatever its readers, and an answer whose line
        # its row does not take leaves none on a question asked with no line, so only the
        # outcome's `answer_set` shows it.
        if target_schema < QUESTION_READERS_MIGRATION:
            lines.append(_question_lines_line(scan, pg_read))
        # A build without the table neither rewrites nor reports a check row: a rollback
        # to it truncates the table (docs/operations/upgrades.md).
        if LINK_CHECKS_MIGRATION <= target_schema < LINK_CHECK_LABELS_MIGRATION:
            lines.append(_check_removals_line(scan))
        if target_schema < DISCLOSURE_MIGRATION:
            lines.append(_disclosure_line(registry, pg_read))
        if target_schema < TURN_PER_ITEM_MIGRATION:
            lines.append(_turns_line(scan))
        if target_schema < CAPTURE_TURNS_MIGRATION:
            lines.append(_capture_turns_line(scan))
        if target_schema < IMPORT_CHUNKS_MIGRATION:
            lines.append(_import_chunks_line(scan))
        lines.append(_change_asks_line(scan))
    return lines
