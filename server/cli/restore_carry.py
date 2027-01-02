"""`loom restore-carry`: the removals a restore of an older backup would lose, on a
ClickHouse-only deployment with no governance journal store or a Loom Lite directory,
recorded before the restore and issued again in the restored copy
(docs/operations/backup-and-recovery.md).

`export` reads the current store and writes the record: the refusal fingerprints of
every delete and erasure, the tombstones of the deletes a writer asked for, of blacklist
sweeps and of an earlier apply's carry, the redactions, an earlier apply's kept heads
among them, the live blacklist patterns, the completed erasures and the grant
revocations, each with its time. It holds no memory value, but unsalted SHA-256 digests
of deleted and redacted values, of the value the head of a redacted version's key, or
the live head a move of that key leads to, serves when the version's row or the head has
no hash, and of the evidence, rejection reason, set-aside note and terms that head holds
when it may serve the version's value, which give away a short or guessable one to
enumeration, and in clear the keys, the writer, class, readers and label entries and
removals the removed rows carry, the ids of the typed records the store holds of a
redacted version's key whose head may serve its value, user ids, each with unsalted hashes
of the emails and names an erasure of it pinned, which confirm a guessed one, erasure
scopes with the namespaces a namespace erasure's plan reaches, the references requests
named, blacklist patterns, grant subjects, the actors and requesters of the removals and
the reasons given for redactions and patterns, because issuing them again needs them: it
is written owner-only.

`apply`, run with every server and worker stopped, issues again in the restored copy each
entry the copy lacks, after reading what it holds, and each erasure completed from the
backup's time on: a second run issues nothing. Under the Postgres authority `loom
reconcile` does this from the other store, and with a journal store from the journal.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections import Counter
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import batched
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, NamedTuple, TextIO

from server.cli._apply import add_apply_flags
from server.cli._ch import OrgFree, reads, run_connected, writes
from server.core.datetimes import (
    UNIX_EPOCH,
    as_aware_utc,
    naive_utc_now,
    to_naive_utc,
    to_naive_utc_second,
)
from server.core.grant_sql import UNENDED_GRANT

if TYPE_CHECKING:
    from server.memory.domain.delete_marks import ChunkRule, Removed
    from server.memory.domain.redaction_lineage import RecordStamp, Version
    from server.memory.store.change_requests import HeldRow, KeptAsks
    from server.memory.store.history import HistoryTarget
    from server.memory.store.rows import IdentityKey
    from server.storage import audit_retention

FORMAT = "loom-restore-carry"
VERSION = 1
END = "end"
# The record's kind of a key a delete removed with no refusal and no call that names it
# (`_UNSERVED_DELETES`).
UNSERVED = "unserved_delete"
WOULD = "would issue"
ISSUED = "issued"
# The guide's steps for a user erasure whose spellings the copy's directory ties otherwise.
SPELLINGS_DOC: Final = (
    "docs/operations/backup-and-recovery.md#when-the-copy-ties-a-user-other-spellings"
)
# A session erasure whose last census is before the point (`_erasure`).
_UNRUN = "no step: its last census found the session empty before the point"
SCRUBBED_WITH = "skipped: scrubbed with an earlier entry's redaction"
# A redaction of the copy's head whose value the store's head serves (`_scrub_beside`).
_VALUE_KEPT = "its value kept, which the store's head still serves"
_NOT_HELD = "skipped: the copy does not hold the version"
# A redaction of a version the copy does not hold (`_absent_version`), and one of whose
# text it holds nothing either, which keeps the version's history row alone.
_KEY_ROWS = "only the rows its key and text select: the copy does not hold the version"
_ROW_ONLY = "only its history row: the copy does not hold the version, nor any text left for it"
# A delete of a key the copy holds no row of, or only the store's tombstone of (`_headless`).
_DERIVED_ROWS = "only the rows derived from the key: the copy does not hold it"
_DELETED_ROWS = "only the rows derived from the key: the copy holds it deleted"
_REMOVED_ROWS = "only the rows derived from the value it removed: the copy holds a later one"
# The version of a memory.delete's key under the other name of a namespace and its derived
# shadow, which the delete tombstoned with the one it removed (`_other_name`).
_OTHER_NAME = "its version under the other name"
_OTHER_ROWS = "the rows derived from its version under the other name"
_UNKEPT = (
    "its tombstone is not kept: the copy's history holds a row at every version below its "
    "head above the one the delete removed, so an export of the copy does not carry it; "
    "keep this record for another restore of the backup"
)
_SUMMARY_ROWS = (
    "only the search rows of the summaries built from the key: the copy holds them deleted"
)
# The apply's exit code when nothing failed and it names an erasure it does not carry, a
# key it leaves that the record does not prove a delete of, a summary it leaves that nothing
# tells whether a delete judged or that it could not flag, or a delete whose tombstone the
# copy's history keeps no version free for, or the point is older than the session erasures
# the record holds.
UNCARRIED_EXIT = 3

# Every org with a refusal or a memory version: a sweep's tombstone records no refusal.
_ORGS = (
    "SELECT DISTINCT org FROM (SELECT org FROM loom.memory_refusals UNION ALL "
    "SELECT org FROM loom.memory_versions) ORDER BY org"
)
# The fingerprint rows a removal wrote for one identity in one second.
_REFUSALS = (
    "SELECT namespace, agent, user_id, session_id, scope_kind, scope_value, actor, "
    "source_class, created_at, arraySort(groupUniqArray((kind, units, toString(digest)))) "
    "AS fingerprints FROM loom.memory_refusals WHERE org = {org:String} "
    "GROUP BY namespace, agent, user_id, session_id, scope_kind, scope_value, actor, "
    "source_class, created_at ORDER BY created_at"
)
# A memory row's label: its entries, their set and the removals it carries (`audit_label`).
_LABEL_COLUMNS = ("input_namespaces", "label_set_id", "reach_removed")
# The columns that say who a memory row is served to: its label and the principals it names
# (`memory_readers`). The record keeps those a removed row holds (`_label`), so the history
# row an apply writes of a version the copy lacks is served to the readers the store's row
# was. An audit row takes the label alone.
_SERVED_COLUMNS = (*_LABEL_COLUMNS, "readers")
# Who wrote a memory row's value and the class of what it was written from, which a removal
# leaves on its row: the record keeps a removed row's, so the history row an apply writes of
# a version the copy lacks names them as the store's row does. A read takes a row that names
# no class for text copied from outside Loom (`provenance.fenced_class`).
_WRITER_COLUMNS = ("actor", "source_class")
_ROW_COLUMNS = (*_WRITER_COLUMNS, *_SERVED_COLUMNS)
# A delete or clear the writer asked for, a tombstone whose value a point refusal of its
# own identity holds, a blacklist sweep's, which records none, or an apply's, which keeps
# the value of the copy's head it tombstoned, older than the one the delete refused, and
# a version of its own: its trace names the delete's (`_entries`). An expiry or
# supersession tombstone of a value its identity also deleted under another key matches
# too: the entry of one that neither a mark nor a call proves says so (`_proofs`). So
# does a move's, unless the row it moved to leads to a live head the store still serves
# (`_moved_live`): `_DELETES` streams those that name no row, or that a sweep or an apply
# wrote, and `_NAMED_DELETES` reads the others a page at a time (`_named_deletes`). The
# tombstone's type, the removed row's, names what was derived from it (`_headless`). A
# withdrawal's tombstone is none of them: it refuses no text, and `memory.restore` can
# undo it.
_DELETE_COLUMNS = (
    "SELECT namespace, agent, user_id, session_id, memory_key, memory_id, version, "
    "if(startsWith(expire_reason, {sweep:String}), expire_reason, '') AS swept, "
    "tombstoned_at, source_trace, memory_type, "
    f"{', '.join(_ROW_COLUMNS)}"
)
_DELETE_MATCH = (
    " FROM loom.memory_versions WHERE org = {org:String} "
    "AND tombstoned_at IS NOT NULL AND NOT startsWith(source_trace, {withdrawn:String}) "
    "AND (startsWith(expire_reason, {sweep:String}) OR "
    "startsWith(source_trace, {carried:String}) OR "
    "(namespace, agent, user_id, session_id, content_sha256) IN (SELECT scope_value, agent, "
    "user_id, session_id, digest FROM loom.memory_refusals WHERE org = {org:String} "
    "AND scope_kind = 'identity' AND kind = 'value')) "
)
# The newest tombstone of each key a delete wrote with no refusal and no call that names
# it, told by its trace (`delete_marks.DELETED_LABEL_TRACE`): of a version under the other
# name of the key a `memory.delete` removed, of one its caller is not served, and of one
# that reads for nobody (`memory.delete_unreadable`). With no refusal a `memory.restore` or
# a write of the text undoes it: a tombstone a later live version holds the text of is
# passed over. A version with no hash is compared by its value.
_UNSERVED_TEXT = "(toStringCutToZero(content_sha256), if(content_sha256 IN ('', '0'), value, ''))"
_UNSERVED_MARK = "tombstoned_at IS NOT NULL AND source_trace = {unserved:String}"
_UNSERVED_DELETES = (
    "SELECT namespace, agent, user_id, session_id, memory_key, gone.1 AS memory_id, "
    "gone.2 AS version, gone.3 AS tombstoned_at, gone.4 AS memory_type FROM ("
    "SELECT namespace, agent, user_id, session_id, memory_key, "
    "groupArrayIf((memory_id, version, assumeNotNull(tombstoned_at), "
    f"toString(memory_type), {_UNSERVED_TEXT}), {_UNSERVED_MARK}) AS marks, "
    f"groupUniqArrayIf(({_UNSERVED_TEXT}, version), tombstoned_at IS NULL) AS served, "
    "arrayReverseSort(m -> m.2, arrayFilter(m -> NOT arrayExists("
    "s -> s.1 = m.5 AND s.2 > m.2, served), marks))[1] AS gone "
    "FROM loom.memory_versions WHERE org = {org:String} "
    "AND (namespace, agent, user_id, session_id, memory_key) IN ("
    "SELECT namespace, agent, user_id, session_id, memory_key FROM loom.memory_versions "
    f"WHERE org = {{org:String}} AND {_UNSERVED_MARK}) "
    "GROUP BY namespace, agent, user_id, session_id, memory_key) WHERE gone.2 > 0"
)
# A tombstone that names another row (`duplicate_of`), as a move's does, and that no
# sweep or apply wrote.
_NAMES_ROW = (
    "duplicate_of != '' AND NOT startsWith(expire_reason, {sweep:String}) "
    "AND NOT startsWith(source_trace, {carried:String})"
)
_DELETES = (
    _DELETE_COLUMNS + _DELETE_MATCH + "AND NOT (" + _NAMES_ROW + ") ORDER BY tombstoned_at "
    "LIMIT 1 BY namespace, agent, user_id, session_id, memory_key, version"
)
_NAMED_DELETES = (
    _DELETE_COLUMNS
    + ", duplicate_of AS moved_to"
    + _DELETE_MATCH
    + "AND "
    + _NAMES_ROW
    + " AND (namespace, agent, user_id, session_id, memory_key, version) > "
    "{after:Tuple(String, String, String, String, String, UInt64)} "
    "ORDER BY namespace, agent, user_id, session_id, memory_key, version "
    "LIMIT 1 BY namespace, agent, user_id, session_id, memory_key, version "
    "LIMIT {page:UInt32}"
)
# The `memory.delete` calls that named each of a list of a namespace, a user and a key,
# the times of each agent and session's, and the latest `memory.clear` call of each scope
# in a list of namespaces: an op's transport writes its audit row once the handler
# returned, after its tombstones, and its subject names the call's input. A delete looks
# for its key under the call's own agent and session, then, when that holds no live row,
# under any of its user's (`handle_memory_delete`); `*` names any, and a session `-` any
# under an agent `*`. A delete names the target and removes the version it is served under
# the target or its derived shadow: a tombstone under either name is the target's calls'.
# A clear tombstones under the name it names alone (`bulk_tombstone_scope`), which is no
# shadow. A clear names a user, an agent or both, and any where it leaves one
# out or names `*`: `*` stands for any here, '' for the empty name. They prove a tombstone that no
# mark names was a removal its writer asked for (`_proofs`): a refusal names its identity
# and a value, never a key, and no time ties it to a key (a clear stamps every tombstone
# with its start and records each page's refusals as it writes them). A call's row from
# this build on names its answer, whether it tombstoned a row, and that tombstone's version,
# agent and session (`handlers.delete_audit_subject`): each call's time, whether its row
# names the answer, and the answer. A clear's row from this build on names the second its
# tombstones carry and their version (`handlers.clear_audit_subject`): each call's time
# and those, 0 for a row that names none. An apply's own delete rows are left out: its
# tombstones are marked, and a run again writes the row after a tombstone an earlier run
# wrote. So is the row of a request to forget whose delete failed or was cancelled
# (`unconfirmed`, `pipeline._audit_forgotten`), which may have tombstoned nothing.
_DELETE_CALLS = (
    "SELECT namespace, JSONExtractString(subject, 'user_id') AS user_id, "
    "JSONExtractString(subject, 'memory_key') AS memory_key, "
    "JSONExtractString(subject, 'agent') AS agent, "
    "JSONExtractString(subject, 'session_id') AS session_id, "
    "groupUniqArray((ts, JSONType(subject, 'tombstoned') = 'Bool' "
    "AND JSONType(subject, 'removed_agent') = 'String' "
    "AND JSONType(subject, 'removed_session_id') = 'String', "
    "JSONExtractBool(subject, 'tombstoned'), "
    "toUInt64OrZero(JSONExtractString(subject, 'version')), "
    "JSONExtractString(subject, 'removed_agent'), "
    "JSONExtractString(subject, 'removed_session_id'))) AS calls "
    "FROM loom.audit_log WHERE org = {org:String} AND event_type = 'memory.delete' "
    "AND NOT JSONExtractBool(subject, 'restore_carry') "
    "AND JSONExtractString(subject, 'outcome') != 'unconfirmed' "
    "AND (namespace, user_id, memory_key) IN {keys:Array(Tuple(String, String, String))} "
    "GROUP BY namespace, user_id, memory_key, agent, session_id"
)
# The rows the `memory.delete` calls of a list of a namespace and a key name as removed,
# by the version, agent and session of each tombstone: the row each answered with and the
# caller's own kept one, tombstoned beside it. A kept version is filed under its person's
# user, which the call need not name (`handlers._own_kept_row`), so its call is found by
# the tombstone alone (`_kept_calls`).
_KEPT_CALLS = (
    "SELECT namespace, memory_key, groupUniqArray((ts, toUInt64OrZero(named.1), named.2, "
    "named.3)) AS calls FROM (SELECT namespace, JSONExtractString(subject, 'memory_key') AS "
    "memory_key, ts, arrayJoin([(JSONExtractString(subject, 'version'), "
    "JSONExtractString(subject, 'removed_agent'), "
    "JSONExtractString(subject, 'removed_session_id')), "
    "(JSONExtractString(subject, 'kept_version'), JSONExtractString(subject, 'kept_agent'), "
    "JSONExtractString(subject, 'kept_session_id'))]) AS named "
    "FROM loom.audit_log WHERE org = {org:String} AND event_type = 'memory.delete' "
    "AND NOT JSONExtractBool(subject, 'restore_carry') "
    "AND JSONExtractBool(subject, 'tombstoned') "
    "AND (namespace, memory_key) IN {keys:Array(Tuple(String, String))}) "
    "WHERE named.1 != '' GROUP BY namespace, memory_key"
)
_CLEAR_CALLS = (
    "SELECT namespace, if(JSONType(subject, 'user_id') = 'String', "
    "JSONExtractString(subject, 'user_id'), '*') AS user_id, "
    "if(JSONType(subject, 'agent') = 'String', JSONExtractString(subject, 'agent'), '*') "
    "AS agent, groupUniqArray((ts, toInt64OrZero(JSONExtractString(subject, 'tombstoned_at')), "
    "toUInt64OrZero(JSONExtractString(subject, 'version')))) AS calls FROM loom.audit_log "
    "WHERE org = {org:String} AND event_type = 'memory.clear' "
    "AND namespace IN {namespaces:Array(String)} GROUP BY namespace, user_id, agent"
)
# Tombstones whose calls one read asks for.
_PROOF_PAGE = 500  # not a setting: the keys one read of a stopped store names
# The tombstones of rows stored with no hash of their value (written before the column, or
# restored from a snapshot entry without one) in a scope with a point refusal: the
# delete's refusal holds the hash of the value, matched in `_unhashed`. So are those of an
# object value whose hash no point refusal of its identity holds: the native JSON column
# drops a null field, so the hash stored of the value sent is not that of the value it
# serves, which the delete refused. A redaction of an unhashed one replaces the value the
# refusal's hash names, and keeps the empty hash: it is matched whatever its value. One of
# a hashed one, which may have been such an object, keeps its hash: it is matched whatever
# its value too, and only a call whose row names it proves it (`hidden`, `_proved`). Each
# is no delete, as in `_named_deletes`, when it is a move's own tombstone and the row it
# moved to (`moved_to`) leads to a live head the store still serves (`_moved_live`), and
# each needs a call as any other (`_proofs`). An apply's tombstone and a sweep's are read
# by `_DELETES`, and a withdrawal's by neither.
_UNHASHED = (
    "SELECT namespace, agent, user_id, session_id, memory_key, memory_id, version, "
    "'' AS swept, tombstoned_at, source_trace, memory_type, "
    f"{', '.join(_ROW_COLUMNS)}, "
    "{served} AS served, "
    "isNotNull(redacted_at) AND content_sha256 IN ('', '0') AS scrubbed, "
    "isNotNull(redacted_at) AND content_sha256 NOT IN ('', '0') AS hidden, "
    "duplicate_of AS moved_to FROM loom.memory_versions "
    "WHERE org = {{org:String}} AND tombstoned_at IS NOT NULL "
    "AND (content_sha256 IN ('', '0') OR ((length(toString(value_json)) > 2 "
    "OR isNotNull(redacted_at)) "
    "AND (namespace, agent, user_id, session_id, content_sha256) NOT IN (SELECT scope_value, "
    "agent, user_id, session_id, digest FROM loom.memory_refusals WHERE org = {{org:String}} "
    "AND scope_kind = 'identity' AND kind = 'value'))) "
    "AND NOT startsWith(source_trace, {{carried:String}}) "
    "AND NOT startsWith(source_trace, {{withdrawn:String}}) "
    "AND NOT startsWith(expire_reason, {{sweep:String}}) "
    "AND (namespace, agent, user_id, session_id) IN (SELECT scope_value, agent, user_id, "
    "session_id FROM loom.memory_refusals WHERE org = {{org:String}} "
    "AND scope_kind = 'identity' AND kind = 'value') "
    "AND (namespace, agent, user_id, session_id, memory_key, version) > "
    "{{after:Tuple(String, String, String, String, String, UInt64)}} "
    "ORDER BY namespace, agent, user_id, session_id, memory_key, version "
    "LIMIT 1 BY namespace, agent, user_id, session_id, memory_key, version "
    "LIMIT {{page:UInt32}}"
)
# The `duplicate_of` of the version below each of a list of tombstones at its key. A move
# writes the tombstone of the key it moved with `duplicate_of` naming the row it moved to,
# over a row that names none, or another (`memory.move` refuses a duplicate as its source).
# A delete of any other row carries the row's own `duplicate_of` onto its tombstone, a
# duplicate's, a redirect's or one a reject or quarantine kept, so its version below names
# the same row.
_BELOW = (
    "SELECT t.namespace AS namespace, t.agent AS agent, t.user_id AS user_id, "
    "t.session_id AS session_id, t.memory_key AS memory_key, t.version AS version, "
    "argMax(v.duplicate_of, v.version) AS below FROM (SELECT r.1 AS namespace, "
    "r.2 AS agent, r.3 AS user_id, r.4 AS session_id, r.5 AS memory_key, r.6 AS version "
    "FROM (SELECT arrayJoin({rows:Array(Tuple(String, String, String, String, String, "
    "UInt64))}) AS r)) AS t INNER JOIN (SELECT namespace, agent, user_id, session_id, "
    "memory_key, version, duplicate_of FROM loom.memory_versions WHERE org = {org:String} "
    "AND (namespace, agent, user_id, session_id, memory_key) IN (SELECT r.1, r.2, r.3, r.4, "
    "r.5 FROM (SELECT arrayJoin({rows:Array(Tuple(String, String, String, String, String, "
    "UInt64))}) AS r))) AS v ON v.namespace = t.namespace AND v.agent = t.agent "
    "AND v.user_id = t.user_id AND v.session_id = t.session_id "
    "AND v.memory_key = t.memory_key WHERE v.version < t.version "
    "GROUP BY t.namespace, t.agent, t.user_id, t.session_id, t.memory_key, t.version"
)
# The rows of each identity with each memory id a move named (`duplicate_of`): whether
# one is a live head, which serves its value, with its hash, the value it serves and the
# digests of what it holds beside it, or else the row it names in turn, which a later
# move, or a redirect a move left that was deleted since, still serves from. With its
# key and version, which tell a move's own tombstone (`_moves`).
_MOVED_TO = (
    "SELECT namespace, toString(memory_id) AS mid, agent, user_id, session_id, memory_key, "
    "version, isNotNull(tombstoned_at) AS gone, "
    "isNull(tombstoned_at) AND isNull(redacted_at) AS live, "
    "toStringCutToZero(content_sha256) AS sha, {served} AS served, {quotes} AS quotes, "
    "{terms} AS terms, duplicate_of AS moved_to FROM loom.memory FINAL "
    "WHERE org = {{org:String}} AND (namespace, agent, user_id, session_id, "
    "toString(memory_id)) IN {{ids:Array(Tuple(String, String, String, String, String))}}"
)
# As `_MOVED_TO`, of the ids with no live head: a fresh row may have taken a key the id
# left, a move's on or a delete's, so the last row of the id at each key it held is read
# from the history, which serves nothing (`_moved_heads`).
_MOVED_LEFT = (
    "SELECT namespace, toString(memory_id) AS mid, agent, user_id, session_id, memory_key, "
    "version, isNotNull(tombstoned_at) AS gone, 0 AS live, "
    "toStringCutToZero(content_sha256) AS sha, {served} AS served, {quotes} AS quotes, "
    "{terms} AS terms, duplicate_of AS moved_to FROM loom.memory_versions FINAL "
    "WHERE org = {{org:String}} AND (namespace, agent, user_id, session_id, "
    "toString(memory_id)) IN {{ids:Array(Tuple(String, String, String, String, String))}} "
    "ORDER BY version DESC LIMIT 1 BY namespace, memory_id, agent, user_id, session_id, "
    "memory_key"
)
# The identities whose rows, a head or any version, hold each of a list of memory ids in
# its namespace (`_holders`).
_HOLDERS = (
    "SELECT DISTINCT namespace, agent, user_id, session_id, toString(memory_id) AS mid "
    "FROM (SELECT namespace, agent, user_id, session_id, memory_id FROM loom.memory_versions "
    "WHERE org = {org:String} AND (namespace, toString(memory_id)) IN "
    "{ids:Array(Tuple(String, String))} UNION ALL SELECT namespace, agent, user_id, "
    "session_id, memory_id FROM loom.memory WHERE org = {org:String} AND "
    "(namespace, toString(memory_id)) IN {ids:Array(Tuple(String, String))})"
)
# The point refusals of a page of `_UNHASHED`: of each tombstone's own identity and the
# hash of its value, as `_DELETES` matches them.
_UNHASHED_HELD = (
    "SELECT DISTINCT scope_value AS namespace, agent, user_id, session_id, "
    "toString(digest) AS digest FROM loom.memory_refusals WHERE org = {org:String} "
    "AND scope_kind = 'identity' AND kind = 'value' "
    "AND (scope_value, agent, user_id, session_id, digest) IN "
    "{keys:Array(Tuple(String, String, String, String, FixedString(64)))}"
)
# The fingerprints the copy holds of those the entries name, by the identity that
# recorded each: a tombstone is read as a delete through a refusal of its own agent and
# session (`_DELETES`), so another identity's row of the value does not stand for it.
_HELD_FINGERPRINTS = (
    "SELECT scope_kind, scope_value, agent, user_id, session_id, kind, units, "
    "toString(digest) AS digest FROM loom.memory_refusals WHERE org = {org:String} AND "
    "(scope_kind, scope_value, agent, user_id, session_id, kind, units, digest) IN "
    "{keys:Array(Tuple(String, String, String, String, String, String, UInt32, "
    "FixedString(64)))}"
)
_FINGERPRINT_KEY = (
    "scope_kind",
    "scope_value",
    "agent",
    "user_id",
    "session_id",
    "kind",
    "units",
    "digest",
)
# Rows of `_UNHASHED` a page: each carries its value, read whole, until it is hashed.
_UNHASHED_PAGE = 500  # not a setting: the values one read of a stopped store holds
# Rows of `_NAMED_DELETES` a page: each page's moves are read before the next.
_NAMED_PAGE = 500  # not a setting: the tombstones one read of a stopped store holds
# A tombstone's identity, less its org, and the page's cursor: the identity and the key.
_UNHASHED_IDENTITY = ("namespace", "agent", "user_id", "session_id")
_UNHASHED_KEY = (*_UNHASHED_IDENTITY, "memory_key")
# A redaction's scrub of a version, which records no refusal: the named version before
# the copies on its key a redaction scrubs with it. An expiry's anonymized row is no
# redaction: its marker's hash under the reason's prefix, which an older build took as a
# caller's `memory.redact` reason too (`is_anonymized` reads those two), and the marker
# value it stores: a caller may write the marker text, whose redaction keeps its hash. With it,
# the hash and served value of the live head of the version's key in the store, and the
# digests of what that head holds beside the value, its quotes and its terms: a
# redaction leaves the live head (`redaction_lineage.later_copies`), so a copy whose head
# the version is keeps a text the store's head still serves (`_head_keeps`), and what it
# holds beside it where the store's head holds the same. A namespace restored from
# another keeps the memory id under other keys, and fresh versions: the key names the
# head. When the key's head serves none, the row it moved to, which `_moved_heads`
# follows to a live one: the last row of the memory at its key, from the history, as a
# fresh row may have taken the key since. And when the store's `memory.redact` call that
# marked it ended (`_REDACTION_ENDS`). Its type and tags name the record schemas its
# typed records are in (`_redaction_entry`).
_REDACTIONS = (
    "SELECT v.namespace AS namespace, v.memory_id AS memory_id, v.version AS version, "
    "v.agent AS agent, v.user_id AS user_id, v.session_id AS session_id, "
    "v.memory_key AS memory_key, v.memory_type AS memory_type, v.tags AS tags, "
    "v.source_trace AS source_trace, "
    f"{', '.join(f'v.{c} AS {c}' for c in _ROW_COLUMNS)}, "
    "v.redaction_reason AS redaction_reason, v.redacted_at AS redacted_at, "
    "toStringCutToZero(v.content_sha256) AS sha, h.head_sha AS head_sha, "
    "h.head_served AS head_served, h.head_quotes AS head_quotes, h.head_terms AS head_terms, "
    "e.ended AS ended, e.ended_at AS ended_at, e.asked_through AS asked_through, "
    "e.redacted_by AS redacted_by, t.moved_to AS moved_to, t.moved_at AS moved_at "
    "FROM loom.memory_versions AS v LEFT JOIN ("
    "SELECT namespace, agent, user_id, session_id, memory_key, memory_id, "
    "toStringCutToZero(content_sha256) AS head_sha, {served} AS head_served, "
    "{quotes} AS head_quotes, {terms} AS head_terms "
    "FROM loom.memory FINAL WHERE org = {{org:String}} AND memory_id IN (SELECT memory_id "
    "FROM loom.memory_versions WHERE org = {{org:String}} AND redacted_at IS NOT NULL) "
    "AND redacted_at IS NULL AND tombstoned_at IS NULL) AS h "
    "ON v.namespace = h.namespace AND v.agent = h.agent AND v.user_id = h.user_id "
    "AND v.session_id = h.session_id AND v.memory_key = h.memory_key "
    "AND v.memory_id = h.memory_id LEFT JOIN ("
    "SELECT namespace, agent, user_id, session_id, memory_key, memory_id, moved_to, "
    "moved_at FROM (SELECT namespace, agent, user_id, session_id, memory_key, memory_id, "
    "duplicate_of AS moved_to, version AS moved_at, tombstoned_at "
    "FROM loom.memory_versions FINAL WHERE org = {{org:String}} AND memory_id IN "
    "(SELECT memory_id FROM loom.memory_versions WHERE org = {{org:String}} "
    "AND redacted_at IS NOT NULL) ORDER BY version DESC "
    "LIMIT 1 BY namespace, agent, user_id, session_id, memory_key, memory_id) "
    "WHERE moved_to != '' AND tombstoned_at IS NOT NULL) AS t "
    "ON v.namespace = t.namespace AND v.agent = t.agent AND v.user_id = t.user_id "
    "AND v.session_id = t.session_id AND v.memory_key = t.memory_key "
    "AND v.memory_id = t.memory_id LEFT JOIN ({ends}) AS e "
    "ON v.namespace = e.namespace AND v.agent = e.agent AND v.user_id = e.user_id "
    "AND v.session_id = e.session_id AND v.memory_key = e.memory_key "
    "AND v.memory_id = e.memory_id AND v.version = e.version AND v.redacted_at = e.mark "
    "WHERE v.org = {{org:String}} AND v.redacted_at IS NOT NULL "
    "AND NOT (toStringCutToZero(v.content_sha256) = {{anonymized_sha:String}} "
    "AND startsWith(v.redaction_reason, {{anonymized:String}}) "
    "AND v.value = {{anonymized_value:String}}) "
    "ORDER BY redacted_at, version LIMIT 1 BY memory_id, version "
    "SETTINGS join_use_nulls = 0"
)
# The audit row of a `memory.redact` call names its version, and its transport writes it
# once the handler returned. A call marks its version and the copies on the key it
# scrubs with one time and text (`reason|actor`, cut and joined), so a row from that time
# on ended the mark of the version it names, and of those that hold the same time and text.
# Calls of one key in one second share the time, and a call that names a version another
# marked in that second marks it again, so a version's text, and that of the version a row
# names, is the last call's. A text is a call's when it ends with the actor of the call's row
# and what is before it is as long as the reason the row says (`_ITS_CALL`): `bob` and
# `team|bob` both end `late|team|bob`, whose reason has 4 characters by one and 9 by the
# other. A version takes the first row that names it whose call its text is. One that has
# none takes another row that names it, or one that names a version of its hash, as the
# copies a call scrubs share it (a placeholder is every text's): with its text, or marked
# again since (another row names it, or its text is another call's) by a call its own text
# is. Of those it takes the first whose call its text is, then the first naming it, then
# one whose version holds its text, then one of its very hash; when two actors' rows are
# alike in all of these, it keeps the first's time and names no actor, as nothing tells
# whose call it was. So it takes no row of a call on another value. One with
# another text it takes only for a version marked again: when its own call stopped before
# its row, that may be another call of its actor on that version. The rows
# that name each version are read first, since an apply writes one for every version it
# marks: of the versions of a key that share a mark, only those without their own are then
# compared with every row of it. A row names its
# memory id as its caller spelled it. A profile version a redaction of another memory
# marked has no row of its own. An apply's row names when the record's last redaction of
# the key ended (`_redacted`), the bound of the change requests it deleted; the store's
# names none. Each names its actor, which the mark holds cut and joined (`_attribution`).
_MARKED_VERSIONS = (
    "SELECT DISTINCT namespace, agent, user_id, session_id, memory_key, memory_id, version, "
    "toStringCutToZero(content_sha256) AS sha, redacted_at AS mark, redaction_reason AS text "
    "FROM loom.memory_versions WHERE org = {org:String} AND redacted_at IS NOT NULL"
)
_COPIES = "(c.sha = w.sha OR c.sha IN ('', '0') OR w.sha IN ('', '0'))"
# Whether a mark's text is that of the call whose row names the actor `by` and a reason of
# `reason` characters, each cut as the mark cuts it; a row that says no length (-1) is
# matched by its actor alone.
_ITS_CALL = (
    "(endsWith({text}, concat('|', substringUTF8({by}, 1, {{by_max:UInt32}}))) "
    "AND ({reason} < 0 OR lengthUTF8({text}) = least({reason}, {{reason_max:UInt32}}) + 1 "
    "+ least(lengthUTF8({by}), {{by_max:UInt32}})))"
)
# A row's length of its call's reason: the audit subject keeps a text's length alone, and
# an empty one as it is (`audit.input_subject`).
_REASON_CHARS = (
    "multiIf(JSONHas(subject, 'reason', 'chars'), "
    "toInt64(JSONExtractUInt(subject, 'reason', 'chars')), "
    "JSONType(subject, 'reason') = 'String', "
    "toInt64(lengthUTF8(JSONExtractString(subject, 'reason'))), -1)"
)
# Each row with the version it names: whether that version's text is its call's (`own`),
# and how many rows name the version from its mark on (`named`).
_NAMING_ROWS = (
    "SELECT n.namespace AS namespace, n.agent AS agent, n.user_id AS user_id, "
    "n.session_id AS session_id, n.memory_key AS memory_key, n.memory_id AS memory_id, "
    "n.version AS version, n.mark AS mark, n.text AS text, n.sha AS sha, a.ts AS ts, "
    "a.asked AS asked, a.by AS by, a.reason AS reason, "
    f"{_ITS_CALL.format(text='n.text', by='a.by', reason='a.reason')} AS own, "
    "count() OVER (PARTITION BY n.namespace, n.agent, n.user_id, n.session_id, "
    "n.memory_key, n.memory_id, n.version, n.mark, n.text) AS named FROM (SELECT "
    "toUUIDOrNull(JSONExtractString(subject, 'memory_id')) AS mid, "
    "JSONExtractUInt(subject, 'version') AS v, ts, "
    "JSONExtractString(subject, 'asked_through') AS asked, "
    f"JSONExtractString(subject, 'redacted_by') AS by, {_REASON_CHARS} AS reason "
    "FROM loom.audit_log "
    "WHERE org = {org:String} AND event_type = 'memory.redact') AS a INNER JOIN "
    f"({_MARKED_VERSIONS}) AS n ON a.mid = n.memory_id AND a.v = n.version "
    "WHERE a.ts >= n.mark"
)
_MARK = "namespace, agent, user_id, session_id, memory_key, memory_id, version, mark"
_REDACTION_ENDS = (
    # The rows alike but for their time are read together: their first, and how many actors
    # they name.
    f"SELECT {_MARK}, 1 AS ended, argMin((call, actors), alike) AS nearest, "
    "nearest.1.1 AS ended_at, nearest.1.2 AS asked_through, "
    "if(nearest.2 > 1, '', nearest.1.3) AS redacted_by FROM ("
    f"SELECT {_MARK}, alike, argMin((ts, asked, by), ts) AS call, uniqExact(by) AS actors "
    f"FROM (SELECT {_MARK}, ts, asked, by, (0, 0, 0, 0) AS alike FROM ({_NAMING_ROWS}) "
    "WHERE own UNION ALL "
    "SELECT w.namespace, w.agent, w.user_id, w.session_id, w.memory_key, w.memory_id, "
    "w.version, w.mark, c.ts, c.asked, c.by, "
    f"(NOT {_ITS_CALL.format(text='w.text', by='c.by', reason='c.reason')}, "
    "c.version != w.version, c.text != w.text, c.sha != w.sha) AS alike "
    f"FROM (SELECT * FROM ({_MARKED_VERSIONS}) WHERE (memory_id, version, mark) NOT IN ("
    f"SELECT memory_id, version, mark FROM ({_NAMING_ROWS}) WHERE own)) AS w "
    f"INNER JOIN ({_NAMING_ROWS}) AS c ON w.namespace = c.namespace AND w.agent = c.agent "
    "AND w.user_id = c.user_id AND w.session_id = c.session_id "
    "AND w.memory_key = c.memory_key AND w.memory_id = c.memory_id AND w.mark = c.mark "
    f"WHERE c.version = w.version OR ({_COPIES} AND (c.text = w.text OR "
    "((c.named > 1 OR NOT c.own) AND "
    f"{_ITS_CALL.format(text='w.text', by='c.by', reason='c.reason')})))) "
    f"GROUP BY {_MARK}, alike) GROUP BY {_MARK}"
)
# The namespace the row an apply's audit row `a` names is stored under: its label's, since
# the audit row of a labelled row is filed under the row's target (`_audit`).
_STORED_UNDER = (
    "if(JSONExtractString(a.subject, 'row_labels', 1, 'namespace') != '', "
    "JSONExtractString(a.subject, 'row_labels', 1, 'namespace'), a.namespace)"
)
# The copy's heads an earlier apply kept, with what it cleared beside the value
# (`_scrub_beside`): its `memory.redact` row names the head, which no mark records, and a
# later restore of an older backup brings the cleared quotes or terms back. The row holds
# the caller's reason as a digest, and its actor; with the digests of the version as its
# history row holds them, which a later write that replaces the head leaves, and one
# marked since is a redaction of its own (`_REDACTIONS`).
_KEPT_HEADS = (
    "SELECT h.namespace AS namespace, h.memory_id AS memory_id, h.version AS version, "
    "h.agent AS agent, h.user_id AS user_id, h.session_id AS session_id, "
    "h.memory_key AS memory_key, "
    "concat({{reason:String}}, '|', a.redactor) AS redaction_reason, a.at AS redacted_at, "
    "a.asked AS asked_through, a.redactor AS redacted_by, "
    f"{', '.join(f'h.{c} AS {c}' for c in _ROW_COLUMNS)}, "
    "h.sha AS sha, h.served AS head_served, h.quotes AS head_quotes, h.terms AS head_terms "
    f"FROM (SELECT {_STORED_UNDER} AS namespace, "
    "toUUIDOrNull(JSONExtractString(subject, 'memory_id')) AS mid, "
    "JSONExtractUInt(subject, 'version') AS v, max(ts) AS at, "
    "argMax(JSONExtractString(subject, 'redacted_by'), ts) AS redactor, "
    "argMax(JSONExtractString(subject, 'asked_through'), ts) AS asked FROM loom.audit_log AS a "
    "WHERE org = {{org:String}} AND event_type = 'memory.redact' "
    "AND JSONExtractBool(subject, 'restore_carry') GROUP BY namespace, mid, v) AS a "
    "INNER JOIN (SELECT namespace, agent, user_id, session_id, memory_key, memory_id, version, "
    f"{', '.join(_ROW_COLUMNS)}, "
    "toStringCutToZero(content_sha256) AS sha, {served} AS served, {quotes} AS quotes, "
    "{terms} AS terms FROM loom.memory_versions FINAL WHERE org = {{org:String}} "
    "AND memory_id IN (SELECT toUUIDOrNull(JSONExtractString(subject, 'memory_id')) "
    "FROM loom.audit_log WHERE org = {{org:String}} AND event_type = 'memory.redact' "
    "AND JSONExtractBool(subject, 'restore_carry')) "
    "AND redacted_at IS NULL AND tombstoned_at IS NULL) AS h "
    "ON a.namespace = h.namespace AND a.mid = h.memory_id AND a.v = h.version"
)
# The reason a kept head's entry names: the apply's row holds the caller's as a digest.
KEPT_REASON = "restore-carry"
# Every change request row the store holds on a key of the org a redaction marked a version
# of, or an apply's `memory.redact` row names the head of (`_KEPT_HEADS`), each once, with
# the hash of its text (`{text_sha}`, `change_requests.ROW_TEXT_SHA`). Under both of the
# key's names (`{target}`, `naming.target_sql`), as a redaction under either deletes them.
_HELD_REQUESTS = (
    "SELECT DISTINCT namespace, agent, user_id, session_id, memory_key, "
    "toString(memory_id) AS mid, toString(fingerprint) AS fp, requester, "
    "{text_sha} AS text_sha FROM loom.memory_change_requests "
    "WHERE org = {org:String} AND ({target}, agent, user_id, session_id, memory_key) IN ("
    "SELECT {target}, agent, user_id, session_id, memory_key FROM loom.memory_versions "
    "WHERE org = {org:String} AND (redacted_at IS NOT NULL OR memory_id IN ("
    "SELECT toUUIDOrNull(JSONExtractString(subject, 'memory_id')) FROM loom.audit_log "
    "WHERE org = {org:String} AND event_type = 'memory.redact' "
    "AND JSONExtractBool(subject, 'restore_carry')))) "
    "ORDER BY namespace, agent, user_id, session_id, memory_key, mid, fp, requester, text_sha"
)
# The shared versions every row of which in either table holds the scrubbed value, with
# the sources each was promoted from and the next shared version of its key (0 for none),
# as `redaction.shared_copies` reads them: a redaction purged the search rows below it of
# each it scrubbed (`scrub_shared_copies`). A backup that copied the shared tables before
# a promotion holds no row a copy lacking the version could select them by. A promotion
# of that value as a key's own text is among them, and keeps the search row that serves
# that value alone (`scrub_shared_copies`): no time or value tells it from a scrub.
_SCRUBBED_SHARED = (
    "SELECT namespace, memory_key, version, next_shared_version, promoted_from FROM ("
    "SELECT namespace, memory_key, version, scrubbed, promoted_from, "
    "leadInFrame(version, 1, toUInt64(0)) OVER (PARTITION BY namespace, memory_key "
    "ORDER BY version ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) "
    "AS next_shared_version FROM (SELECT namespace, memory_key, version, "
    "min(value = {redacted:String}) AS scrubbed, "
    "groupUniqArrayArray(promoted_from) AS promoted_from FROM ("
    "SELECT namespace, memory_key, version, value, promoted_from FROM loom.shared "
    "WHERE org = {org:String} UNION ALL "
    "SELECT namespace, memory_key, version, value, promoted_from FROM loom.shared_versions "
    "WHERE org = {org:String}) WHERE (namespace, memory_key) IN ("
    "SELECT namespace, memory_key FROM loom.shared WHERE org = {org:String} "
    "AND value = {redacted:String} UNION ALL "
    "SELECT namespace, memory_key FROM loom.shared_versions WHERE org = {org:String} "
    "AND value = {redacted:String}) GROUP BY namespace, memory_key, version)) "
    "WHERE scrubbed ORDER BY namespace, memory_key, version"
)
# The shared versions of `org` no row of which holds the scrubbed value, promoted from a key
# a redaction marked a version of, with the sources each was promoted from: a copy of the
# redacted text among them is one the store kept, promoted since (`_scrub_shared_copies`).
_KEPT_SHARED = (
    "SELECT namespace, memory_key, version, groupUniqArrayArray(promoted_from) AS promoted_from "
    "FROM (SELECT namespace, memory_key, version, value, promoted_from FROM loom.shared "
    "WHERE org = {org:String} UNION ALL "
    "SELECT namespace, memory_key, version, value, promoted_from FROM loom.shared_versions "
    "WHERE org = {org:String}) GROUP BY namespace, memory_key, version "
    "HAVING NOT max(value = {redacted:String}) AND hasAny(promoted_from, ("
    "SELECT groupUniqArray(concat(org, '/', namespace, '/', agent, '/', user_id, '/', "
    "session_id, '/', memory_key)) FROM loom.memory_versions "
    "WHERE org = {org:String} AND redacted_at IS NOT NULL)) "
    "ORDER BY namespace, memory_key, version"
)
# The shared copies an apply's `memory.redact` row of a version its copy held names, with
# the key they were promoted from (`_redacted`).
_APPLY_SHARED = (
    f"SELECT {_STORED_UNDER} AS namespace, "
    "JSONExtractString(subject, 'shared_source') AS source, "
    "JSONExtractRaw(subject, 'shared') AS shared FROM loom.audit_log AS a "
    "WHERE org = {org:String} AND event_type = 'memory.redact' "
    "AND JSONExtractString(subject, 'shared_source') != ''"
)
# The history rows an apply wrote of the versions its copy lacked, whose traces name the
# shared copies the store's redaction scrubbed (`_absent_version`).
_APPLY_REDACTED = (
    "SELECT DISTINCT namespace, agent, user_id, session_id, memory_key, source_trace "
    "FROM loom.memory_versions WHERE org = {org:String} AND redacted_at IS NOT NULL "
    "AND startsWith(source_trace, {carried:String})"
)
# The copy's versions of the entries, each as its newest row holds it: a row written again
# without the mark serves its text again, which any() over the rows would read as marked.
# And whether each row of it is the one an apply wrote of a version its copy lacked
# (`_keep_redaction`).
_COPY_VERSIONS = (
    "SELECT toString(memory_id) AS mid, version, any(redacted_at) AS redacted_at, "
    f"{', '.join(f'any({c}) AS {c}' for c in _LABEL_COLUMNS)}, "
    "min(startsWith(source_trace, {carried:String}) "
    "AND position(source_trace, {kept:String}) > 0) AS kept "
    "FROM loom.memory_versions FINAL WHERE org = {org:String} "
    "AND (memory_id, version) IN {pairs:Array(Tuple(UUID, UInt64))} GROUP BY memory_id, version"
)
# The live heads among those versions, with the value each serves and, of what it holds
# beside the value, whether it holds quotes and terms, and the digest of each. With its
# own mark: a backup copies its tables one after another, so the copy can hold a head
# whose history row it lacks.
_COPY_HEADS = (
    f"SELECT toString(memory_id) AS mid, version, redacted_at, {', '.join(_LABEL_COLUMNS)}, "
    "{served} AS served, "
    "{holds_quotes} AS holds_quotes, {holds_terms} AS holds_terms, {quotes} AS quotes, "
    "{terms} AS terms FROM loom.memory FINAL WHERE org = {{org:String}} "
    "AND (memory_id, version) IN {{pairs:Array(Tuple(UUID, UInt64))}} AND tombstoned_at IS NULL"
)
# When an apply's redaction of each of those versions last ended in the copy since the
# export: it writes the version's audit row once `redact_version` returned, or once it
# finds the version marked by an earlier entry's call (`_redaction`).
_REDACTED_BY_APPLY = (
    "SELECT toString(toUUIDOrNull(JSONExtractString(subject, 'memory_id'))) AS mid, "
    "JSONExtractUInt(subject, 'version') AS version, max(ts) AS last "
    "FROM loom.audit_log WHERE org = {org:String} AND event_type = 'memory.redact' "
    "AND ts >= {exported:DateTime64(3)} AND JSONExtractBool(subject, 'restore_carry') "
    "AND (toUUIDOrNull(JSONExtractString(subject, 'memory_id')), "
    "JSONExtractUInt(subject, 'version')) IN {pairs:Array(Tuple(UUID, UInt64))} "
    "GROUP BY mid, version"
)
# When an apply of the record last finished each carry asked for in the copy since the
# export: it writes a delete's row once its tombstone and the rows derived from the value
# are retired, and a sweep's once every tombstone of the sweep it wrote or finished is
# (`_carried`, `_sweeps_audited`). A row from before a tombstone vouches for none of it:
# a copy whose audit log the restore left holds an earlier apply's rows of the record.
_CARRIED_BY_APPLY = (
    f"SELECT event_type, {_STORED_UNDER} AS namespace, "
    "JSONExtractString(subject, 'agent') AS agent, "
    "JSONExtractString(subject, 'user_id') AS user_id, "
    "JSONExtractString(subject, 'session_id') AS session_id, "
    "JSONExtractString(subject, 'memory_key') AS memory_key, "
    "JSONExtractString(subject, 'pattern_id') AS pattern_id, max(ts) AS last "
    "FROM loom.audit_log AS a "
    "WHERE org = {org:String} AND event_type IN ('memory.delete', 'blacklist.sweep') "
    "AND ts >= {exported:DateTime64(3)} AND JSONExtractBool(subject, 'restore_carry') "
    f"AND (event_type, {_STORED_UNDER}, agent, user_id, session_id, memory_key, pattern_id) IN "
    "{keys:Array(Tuple(String, String, String, String, String, String, String))} "
    "GROUP BY event_type, namespace, agent, user_id, session_id, memory_key, pattern_id"
)
# Of the keys whose deleted value the copy holds no live row of (`_bound`), those with a
# live search row, by the oldest's version, and those whose memory.set chunks hold a live
# row, by its user and the oldest's time: a backup that copied loom.memory before a key
# was written, or the derived tables before its delete and loom.memory after, holds them
# (`_headless`, `_later_head`). The columns of
# each row's versions alike go in PREWHERE, before FINAL: the search rows' sort-key
# columns, and a chunk's parent key, which its session (`memory.set:<key>`, a sort-key
# column) names; `tombstoned_at` after it.
_HEADLESS_VECTORS = (
    "SELECT namespace, agent, user_id, session_id, memory_key, min(version) AS lowest "
    "FROM loom.memory_embeddings FINAL PREWHERE org = {org:String} "
    "AND (namespace, agent, user_id, session_id, memory_key) IN "
    "{keys:Array(Tuple(String, String, String, String, String))} "
    "WHERE tombstoned_at IS NULL "
    "GROUP BY namespace, agent, user_id, session_id, memory_key"
)
_HEADLESS_CHUNKS = (
    "SELECT namespace, parent_memory_key AS memory_key, user_id, min(created_at) AS first "
    "FROM loom.memory_chunks FINAL PREWHERE org = {org:String} "
    "AND (namespace, session_id, parent_memory_key) IN "
    "{keys:Array(Tuple(String, String, String))} WHERE tombstoned_at IS NULL "
    "GROUP BY namespace, memory_key, user_id"
)
# And of those keys, the oldest active typed record of each writer, and the first run of
# each procedure key, under the key's target, which a row under its derived shadow writes
# them under too: what `retire_headless` closes and deletes of a kind's or a procedure's
# key.
_HEADLESS_RECORDS = (
    "SELECT namespace, identity_agent AS agent, user_id, session_id, memory_key, "
    "min(version) AS lowest FROM loom.memory_records FINAL PREWHERE org = {org:String} "
    "AND (namespace, memory_key) IN {keys:Array(Tuple(String, String))} "
    "WHERE status = 'active' AND tombstoned_at IS NULL "
    "GROUP BY namespace, agent, user_id, session_id, memory_key"
)
_HEADLESS_RUNS = (
    "SELECT namespace, memory_key, toStartOfSecond(min(ts)) AS first "
    "FROM loom.procedure_runs WHERE org = {org:String} "
    "AND (namespace, memory_key) IN {keys:Array(Tuple(String, String))} "
    "GROUP BY namespace, memory_key"
)
_HEADLESS_KEY = ("namespace", "agent", "user_id", "session_id", "memory_key")
# And the summaries built from those keys that the copy holds, with the source tag each
# names, whether it is tombstoned, whether it is redacted, and whether it is up for review
# since a delete of a source of it (`_summaries`): a tag is matched after FINAL, so a
# summary whose head no longer names the source is not read.
_SUMMARIES = (
    "SELECT namespace, agent, user_id, session_id, memory_key, version, source, "
    "tombstoned_at IS NOT NULL AS gone, redacted_at IS NOT NULL AS redacted, "
    "status = 'conflicted' "
    "AND arrayExists(t -> startsWith(t, 'stale-source:'), tags) AS flagged "
    "FROM loom.memory FINAL ARRAY JOIN tags AS source PREWHERE org = {org:String} "
    "AND namespace IN {namespaces:Array(String)} WHERE has(tags, 'consolidated') "
    "AND (tombstoned_at IS NULL OR redacted_at IS NULL) "
    "AND (namespace, source) IN {keys:Array(Tuple(String, String))}"
)
# And the live rows of the keys a summary written after a delete of one names, which may
# have been its source (`_unjudged`).
_LIVE_SOURCES = (
    "SELECT namespace, agent, user_id, session_id, memory_key, version "
    "FROM loom.memory FINAL PREWHERE org = {org:String} "
    "AND (namespace, memory_key) IN {keys:Array(Tuple(String, String))} "
    "WHERE tombstoned_at IS NULL"
)
_CARRIED_KEY = (
    "event_type",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "memory_key",
    "pattern_id",
)
_COPY_PATTERNS = (
    "SELECT DISTINCT toString(pattern_id) AS pid FROM loom.blacklist "
    "WHERE pattern_id IN {ids:Array(UUID)}"
)
_BLACKLIST = (
    "SELECT pattern_id, org, namespace, pattern, pattern_type, scope, reason, created_by, "
    "created_at FROM loom.blacklist FINAL WHERE tombstoned_at IS NULL ORDER BY created_at"
)
# The ledger's erasures, completed or not, whose request the live ledger holds: the
# export appends `LIVE_LEDGER` to this `WHERE`. With the `detail` of each, where a user's
# saga pins its person hashes and the hashes of its spellings, their addresses and the
# spellings that name the user alone (`saga_steps.pin_person_hashes`).
_ERASURES = (
    "SELECT id, org, scope_type, scope_value, purge, requester, urgency, mirror_marked, "
    "reference, requested_at, status, completed_at, verified_at AS census_at, detail "
    "FROM loom.erasure_requests FINAL WHERE "
)
# The session erasures each org completed, by the audit row of their completion, which
# outlives the ledger's rows. A session saga writes it before its completed row, and fails
# when it is not written. A run again writes another under its id, with the request it
# names: one after a completed row that failed, or an apply's rerun, deletes the turns
# written since the last run, so the last stands. Its census time is the latest of any
# run's, whose deletes came before it, as a run the recovery worker took over may write
# its receipt last; none when a receipt names none (an older build's). Its request time
# is the earliest a receipt names, or its first receipt's when that is earlier: an older
# build's receipt names none, and an apply's names the apply's time (`_session_erasures`).
# With the latest start of a run a receipt names, by its `erasure.started` row: that run
# deleted from its start on, before its census (`_run_in_backup`); none when no receipt
# names a run whose start the log holds (an older build's, an apply's).
_SESSION_ERASURES = (
    "SELECT id, org, scope_value, argMin(requester, ts) AS requester, "
    "min(asked) AS requested_at, min(ts) AS first_at, max(ts) AS completed_at, "
    "if(countIf(isNull(census)) > 0, NULL, max(census)) AS verified_at, "
    "max(started) AS run_from FROM (SELECT JSONExtractString(c.subject, 'erasure_id') AS id, "
    "c.org AS org, JSONExtractString(c.subject, 'scope_value') AS scope_value, "
    "JSONExtractString(c.subject, 'requester') AS requester, c.ts AS ts, "
    "parseDateTime64BestEffortOrNull(JSONExtractString(c.subject, 'verified_at'), 6, 'UTC') "
    "AS census, parseDateTime64BestEffortOrNull(JSONExtractString(c.subject, "
    "'requested_at'), 6, 'UTC') AS asked, s.started AS started FROM loom.audit_log AS c "
    "LEFT JOIN (SELECT org, JSONExtractString(subject, 'erasure_id') AS id, "
    "JSONExtractString(subject, 'run') AS run, toDateTime64(min(ts), 6, 'UTC') AS started "
    "FROM loom.audit_log WHERE event_type = 'erasure.started' "
    "AND JSONExtractString(subject, 'scope_type') = 'session' "
    "AND JSONExtractString(subject, 'run') != '' GROUP BY org, id, run) AS s "
    "ON c.org = s.org AND JSONExtractString(c.subject, 'erasure_id') = s.id "
    "AND JSONExtractString(c.subject, 'run') = s.run "
    "WHERE c.event_type = 'erasure.completed' "
    "AND JSONExtractString(c.subject, 'scope_type') = 'session') "
    "GROUP BY id, org, scope_value ORDER BY completed_at SETTINGS join_use_nulls = 1"
)
# The receipt of each erasure of the store but a session's, which `_SESSION_ERASURES`
# reads, with its latest time: `erasure.completed` names the scope as the saga shows it
# (`saga._audit_completed`), and outlives the ledger row for the audit log's retention
# (`_late_erasures`). An apply's rerun is a completion too: it may be the only receipt.
# And its earliest: the scope writes unfenced from a first completion on, which a later run
# the ledger keeps alone may not have run every step after (`_first_completion`).
_RECEIPTS = (
    "SELECT JSONExtractString(subject, 'erasure_id') AS id, org, "
    "JSONExtractString(subject, 'scope_type') AS scope_type, "
    "JSONExtractString(subject, 'scope_value') AS scope_value, max(ts) AS last_at, "
    "min(ts) AS first_at "
    "FROM loom.audit_log WHERE event_type = 'erasure.completed' "
    "AND JSONExtractString(subject, 'scope_type') != 'session' "
    "GROUP BY id, org, scope_type, scope_value"
)
# The completed ledger rows but a session's that the live ledger leaves out and its TTL
# has not dropped yet, the last day of the 90: an older build wrote the receipt of one
# best effort (`saga.RECEIPTS_MIGRATION`). Its scope as stored, which names a mirror the
# receipt shows as `-`; a speaker's stored form is never read.
_LEDGER_LATE = (
    "SELECT toString(id) AS id, org, scope_type, if(scope_type = 'speaker', '', scope_value) "
    "AS scope_value, completed_at AS last_at FROM loom.erasure_requests FINAL "
    "WHERE status = 'completed' AND scope_type != 'session' AND NOT ({live}) "
    "AND completed_at IS NOT NULL"
)
# The record's kind of an erasure the store completed that it does not carry: its request
# is older than the live ledger, and an apply names it (`_uncarried_erasures`).
LATE = "late_erasure"
# The orgs of the deployment's own directory that are not active (no router).
_ORG_STATES = "SELECT org, state FROM loom.org_directory FINAL WHERE state != 'active'"
_SESSION_OF = (
    "JSONExtractString(JSONExtractString(subject, 'scope_value'), 'namespace') AS ns, "
    "JSONExtractString(JSONExtractString(subject, 'scope_value'), 'session_id') AS sid"
)
# The session erasures an `erasure.started` row names that no receipt closes: a saga that
# never completed, or a receipt that was lost. Each run of the saga writes a start before
# its steps (`saga.run_saga`), and each start is closed on its own, by a row that shows
# what its run deleted is carried: its run's own `erasure.completed` row, which names the
# run (`run`); its own `erasure.failed` row, after which it deletes no more, once a
# receipt of the saga names a census later than that row by more than the erasure ledger's
# bound on the clocks' skew (`skew`), which the record carries; or a receipt the apply
# wrote in its own process after it (`restore_carry`), with every other process stopped.
# Another run's receipt does not close it, whatever its census: a run paused after its
# start may delete after that census. A start that names no run, an older build's, is
# closed by a receipt that names none no later than its census, or its own time when it
# names none, and by one whose census is later than the start by more than that bound:
# that build writes a start at the request alone. Either is also closed by another
# request's receipt of the session from `run_days` after the start on, once the started
# saga deletes no more: one before then may be followed by its resumed deletes. A run
# again is not bounded by the first start: an apply's rerun names its own time as the
# request's (`_rerun`), which its later runs read. A session is its parsed namespace and
# id, however its scope was spelled; one with no completion row reads as completed at 1970
# (`join_use_nulls = 0`). `run_open` tells a saga with an open start that names a run.
# Starts from `since`, from where the audit log holds every row
# (`audit_retention.kept_from`), on, or every start the log holds when its record is not
# whole: expired rows go at each part's own TTL merge, so a start past it may have left
# while its saga still deleted (`sessions_from`).
_SESSION_RECEIPTS = (
    "FROM loom.audit_log WHERE event_type = 'erasure.completed' "
    "AND JSONExtractString(subject, 'scope_type') = 'session'"
)
_SESSIONS_OPEN = (
    "SELECT id, org, any(scope_value) AS scope_value, min(ts) AS started_at, "
    "max(ts) AS last_started, max(open AND run != '') AS run_open FROM (SELECT s.id AS id, "
    "s.org AS org, s.ns AS ns, s.sid AS sid, s.scope_value AS scope_value, s.ts AS ts, "
    "s.run AS run, c.done_at < s.ts + INTERVAL {run_days:UInt32} DAY "
    "AND NOT arrayExists(y -> y.1 = s.run AND arrayExists("
    "x -> x.3 >= y.2 + INTERVAL {skew:UInt32} SECOND, r.runs), f.runs) "
    "AND NOT arrayExists(x -> if(s.run != '', "
    "x.1 = s.run OR x.4 >= s.ts, (x.1 = '' AND x.2 >= s.ts) "
    "OR x.3 >= s.ts + INTERVAL {skew:UInt32} SECOND), r.runs) AS open "
    "FROM (SELECT JSONExtractString(subject, 'erasure_id') AS id, org, "
    f"JSONExtractString(subject, 'scope_value') AS scope_value, {_SESSION_OF}, ts, "
    "JSONExtractString(subject, 'run') AS run FROM loom.audit_log "
    "WHERE event_type = 'erasure.started' AND JSONExtractString(subject, 'scope_type') = "
    "'session' AND ts >= {since:DateTime64(3)}) AS s "
    f"LEFT JOIN (SELECT org, {_SESSION_OF}, max(ts) AS done_at {_SESSION_RECEIPTS} "
    "GROUP BY org, ns, sid) AS c ON s.org = c.org AND s.ns = c.ns AND s.sid = c.sid "
    # Each receipt of the saga as (the run it names, the census it names or its own time,
    # the census it names or 1970, its own time when the apply wrote it in its own process
    # or 1970): `x.1` to `x.4` above.
    "LEFT JOIN (SELECT org, JSONExtractString(subject, 'erasure_id') AS id, "
    "groupArray((JSONExtractString(subject, 'run'), ifNull(census, toDateTime64(ts, 6, "
    "'UTC')), ifNull(census, toDateTime64(0, 6, 'UTC')), "
    "if(JSONExtractBool(subject, 'restore_carry'), toDateTime64(ts, 6, 'UTC'), "
    "toDateTime64(0, 6, 'UTC')))) AS runs FROM (SELECT *, "
    "parseDateTime64BestEffortOrNull(JSONExtractString(subject, 'verified_at'), 6, 'UTC') "
    f"AS census {_SESSION_RECEIPTS}) GROUP BY org, id) AS r "
    "ON s.org = r.org AND s.id = r.id "
    # The runs of the saga whose failed row landed, which delete no more after it, as
    # (the run, the row's time): `y.1` and `y.2` above.
    "LEFT JOIN (SELECT org, JSONExtractString(subject, 'erasure_id') AS id, "
    "groupArray((JSONExtractString(subject, 'run'), ts)) AS runs FROM loom.audit_log "
    "WHERE event_type = 'erasure.failed' AND JSONExtractString(subject, 'run') != '' "
    "GROUP BY org, id) AS f ON s.org = f.org AND s.id = f.id"
    ") GROUP BY id, org, ns, sid HAVING max(open) "
    "ORDER BY started_at SETTINGS join_use_nulls = 0"
)
# When a process that may have written a saga's receipt best effort last beat, on the
# server's clock as written: a build before the receipts' migration, whatever its version
# (every build ran user and namespace sagas), and when this build's first process applied
# that migration, before which only such a build ran: a build before migration 176 kept
# only its own beats an hour old.
_BEST_EFFORT_BEAT = (
    "SELECT (SELECT toUnixTimestamp64Milli(max(heartbeat_at)) FROM loom.instances "
    "WHERE schema_version < {receipts:UInt32}) AS newest_ms, "
    "(SELECT toUnixTimestamp(min(applied_at)) FROM loom._migrations "
    "WHERE startsWith(filename, {receipts_file:String})) AS applied_s"
)
# The grants that ended, by a revoke or past their expiry with no revoke, which nothing
# sweeps. A later grant replaces the ended head: FINAL reads only the head.
_ENDED_GRANTS = (
    "SELECT org, namespace, subject, ifNull(revoked_at, expires_at) AS ended_at "
    f"FROM loom.namespace_grants FINAL WHERE NOT ({UNENDED_GRANT}) ORDER BY ended_at"
)
# The carried erasures the copy holds a checkpoint of later than the point, one an apply
# of the record wrote aside, and those it completed left out.
_LATER_CHECKPOINTS = (
    "SELECT toString(id) AS erasure_id, max(last_checkpoint_at) AS at FROM loom.erasure_requests "
    "WHERE id IN {ids:Array(UUID)} AND actor != {actor:String} AND id NOT IN (SELECT id "
    "FROM loom.erasure_requests WHERE id IN {ids:Array(UUID)} AND actor = {actor:String} "
    "AND status = 'completed') GROUP BY id HAVING max(last_checkpoint_at) > {point:DateTime}"
)
# The addresses of the email aliases, in any state, whose person is none of a user's
# spellings: `person_aliases.delete` takes one of them at an address of the user's.
_OTHERS_ALIASES = (
    "SELECT DISTINCT address FROM loom.person_aliases WHERE org = {org:String} "
    "AND NOT has({spellings:Array(String)}, person)"
)
# Every erasure the copy holds unfinished, whatever its age, with its scope when it is a
# user's, a namespace's or a list of namespaces, which its refusals name
# (`_uncarried_erasures`).
_COPY_UNFINISHED = (
    "SELECT toString(id) AS erasure_id, org, scope_type, status, failure_reason, "
    "if(scope_type IN ('user_id', 'namespace', 'namespace_list'), scope_value, '') "
    "AS scope_value "
    "FROM loom.erasure_requests FINAL WHERE status != 'completed'"
)
# Whether an earlier apply of the record completed an erasure in the copy, its request
# older than the live ledger or not.
_APPLY_COMPLETED = (
    "SELECT 1 AS hit FROM loom.erasure_requests WHERE id = {id:UUID} AND org = {org:String} "
    "AND actor = {actor:String} AND status = 'completed' LIMIT 1"
)
_COMPLETED_IN_COPY = (
    "SELECT toString(id) AS erasure_id FROM loom.erasure_requests FINAL "
    "WHERE id IN {ids:Array(UUID)} AND status = 'completed'"
)
_COPY_GRANTS = (
    "SELECT org, namespace, subject, granted_at, revoked_at, expires_at "
    "FROM loom.namespace_grants FINAL "
    "WHERE (org, namespace, subject) IN {keys:Array(Tuple(String, String, String))}"
)
_GRANTEE = ("org", "namespace", "subject")
_GROUP = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "scope_kind",
    "scope_value",
    "actor",
    "source_class",
)


def _add_restore_carry_parser(sub: Any) -> None:
    p = sub.add_parser(
        "restore-carry",
        help="On a ClickHouse-only deployment with no governance journal store, or a Loom "
        "Lite directory: record the deletes, sweeps, redactions, refusals, erasures, "
        "blacklist patterns and grant revocations before a restore, and issue them again "
        "in the restored copy.",
    )
    csub = p.add_subparsers(dest="subcommand", required=True)  # tags cli.restore-carry.<cmd>
    e = csub.add_parser(
        "export",
        help="Write the record of removals from the current store into a new owner-only file. It "
        "holds no memory value, but SHA-256 digests of deleted and redacted values, of the "
        "value the head of a redacted version's key, or the live head a move of that key leads "
        "to, serves when the version's row or the head has no hash, and of the evidence, "
        "rejection reason, set-aside note and terms that head holds when it may serve the "
        "version's value, which give away a short or guessable one to enumeration, and in clear "
        "the keys, the writer, class, readers and label entries and removals the removed rows "
        "carry, the ids of the typed records the store holds of such a key, user ids, each with "
        "unsalted hashes of the emails and names an erasure of it pinned, which confirm a guessed "
        "one, erasure scopes with the namespaces a namespace erasure's plan reaches, the "
        "references requests named, "
        "blacklist patterns, grant subjects, the actors and requesters of the removals and the "
        "reasons given for redactions and patterns. Stop every server and worker first. Reads "
        "only.",
    )
    e.add_argument("--out", required=True, type=Path, help="the file to write; must not exist")
    e.add_argument(
        "--older-commands-stopped",
        help="when the last `loom` command of a build before the erasure receipts' migration "
        "that the deployment ran stopped (ISO 8601, UTC when no offset), or when the last "
        "server of such a build stopped when no such command ran after it: such a command, "
        "`loom erasure-re-verify --resume` among them, writes an erasure's receipt best "
        "effort and beats into no `loom.instances` row. Required once a process of such a "
        "build beat into the store; the record's erasures hold from no earlier",
    )
    e.set_defaults(func=_cmd_export)
    a = csub.add_parser(
        "apply",
        help="Issue again in the restored copy every removal of the record it lacks, and "
        "every erasure completed from the backup's time on. Stop every server and worker "
        "first. Dry run by default.",
    )
    a.add_argument(
        "--file", required=True, type=Path, help="the record `restore-carry export` wrote"
    )
    a.add_argument(
        "--point",
        required=True,
        help="the time the restored backup started, from the backup's own record (ISO "
        "8601, UTC when no offset); an earlier time runs again an erasure that completed "
        "in between, and a later one is refused when the copy lacks an erasure it skips",
    )
    a.add_argument(
        "--backup-end",
        required=True,
        help="the time the restored backup finished, from the same record (ISO 8601, UTC "
        "when no offset); when it gives no exact end, a time no earlier: a session "
        "erasure whose last run overlapped the time the backup may have run, from the "
        "clocks' skew before --point to that after this time, is not carried when the copy "
        "holds a row of its session, which may be a turn written since, nor is another "
        "erasure that first completed (a speaker's: was requested) before this time and "
        "the skew when the copy holds a row of its scope or a step left changes rows no "
        "census counts, and a copy that holds a later "
        "checkpoint of a carried erasure is refused. A Lite copy of a stopped directory "
        "ends at --point: pass the same time",
    )
    a.add_argument(
        "--other-deployment",
        action="store_true",
        help="apply although the copy records another deployment id than the record, or "
        "none: a copy taken before its deployment recorded one. Check first that the copy "
        "is this deployment's",
    )
    a.add_argument(
        "--past-erasure-window",
        action="store_true",
        help="apply although the point is older than the erasures the record holds (its "
        "export less the ledger's 89 days), or than its session erasures (from where the "
        "audit log held every row, under its retention and a shorter one before, with a "
        "session saga's 7 days after it), or than the last run of a build that wrote an "
        "erasure's receipt best effort: every other kind is carried, and an erasure "
        "requested before then is not. The apply names the line of the record that holds "
        "the refusals of each, says when erasures may be missing, and exits 3: send "
        "`erasure.request` for its user, namespace or session again",
    )
    a.add_argument(
        "--checkpoints-after-point",
        action="store_true",
        help="run again from the steps done more than the clocks' skew before the point (a "
        "session's saga from its "
        "first, or from none when the copy is later than its last census by more than the "
        "clocks' skew) each carried "
        "erasure the copy holds a later checkpoint of, which is "
        "refused otherwise: for a backup that copied "
        "the erasure ledger after a saga's later steps, which a checkpoint at or before "
        "the backup's end time and the clocks' skew after it shows. A store that is not "
        "a restored copy, or a point earlier than the backup's start, holds such "
        "checkpoints too",
    )
    add_apply_flags(a, writes="issue the removals again")
    a.set_defaults(func=_cmd_apply)


_UNDER_POSTGRES = (
    "under the Postgres authority `loom reconcile` runs the removals again after a restore"
)
_WITH_JOURNAL = (
    "with a governance journal store `loom reconcile` makes the journal's removals again "
    "after a restore and lists the rest to issue again"
)


def _reconciled() -> str:
    """Why restore-carry refuses, or '' on a ClickHouse-only deployment with no governance
    journal store: under the Postgres authority, or with a journal store, `loom reconcile`
    runs the removals again. Its replay and an apply do not compose: an erasure the replay
    ran again is a checkpoint after the backup to an apply, which then refuses the copy."""
    from server.core import governance_journal_store as journal_store
    from server.core import pg

    if pg.enabled():
        return _UNDER_POSTGRES
    return _WITH_JOURNAL if journal_store.configured() else ""


def _refused_for_reconcile() -> bool:
    if why := _reconciled():
        print(f"loom restore-carry: refused: {why}", file=sys.stderr)
    return bool(why)


def _cmd_export(args: argparse.Namespace) -> int:
    from server.cli._proc import TERMINATED_EXIT, Terminated, cancel_on_sigterm

    if _refused_for_reconcile():
        return 2
    stopped = args.older_commands_stopped
    try:
        commands_stopped = None if stopped is None else _at(stopped)
    except ValueError:
        print(
            f"loom restore-carry: --older-commands-stopped {stopped!r} is not an ISO 8601 time",
            file=sys.stderr,
        )
        return 2
    # A later one would refuse every point of the record, once the store is restored.
    if commands_stopped is not None and commands_stopped > datetime.now(UTC):
        print(
            f"loom restore-carry: --older-commands-stopped {stopped!r} is later than now",
            file=sys.stderr,
        )
        return 2

    async def _go(ch: Any) -> int:
        return await cancel_on_sigterm(export(ch, args.out, commands_stopped=commands_stopped))

    try:
        return run_connected(_go, org_free=reads("records the removals a restore would lose"))
    except Terminated:
        return TERMINATED_EXIT


def _cmd_apply(args: argparse.Namespace) -> int:
    from server.cli.hygiene import _bucket_client_installed

    if _refused_for_reconcile():
        return 2
    try:
        point = _at(args.point)
    except ValueError:
        print(
            f"loom restore-carry: --point {args.point!r} is not an ISO 8601 time", file=sys.stderr
        )
        return 2
    try:
        backup_end = _at(args.backup_end)
    except ValueError:
        print(
            f"loom restore-carry: --backup-end {args.backup_end!r} is not an ISO 8601 time",
            file=sys.stderr,
        )
        return 2
    if not args.dry_run and not _bucket_client_installed():
        return 2  # an erasure lists the document bucket

    async def _go(ch: Any) -> int:
        return await apply_record(
            args.file,
            point,
            apply=not args.dry_run,
            ch=ch,
            other_deployment=args.other_deployment,
            past_window=args.past_erasure_window,
            checkpoints_after_point=args.checkpoints_after_point,
            backup_end=backup_end,
        )

    return run_connected(_go, org_free=_apply_org_free(args))


def _apply_org_free(args: argparse.Namespace) -> OrgFree:
    """What the apply does to the stores: its dry run reads."""
    if args.dry_run:
        return reads("lists the removals an apply would issue")
    return writes("issues removals again in a restored copy")


# --------------------------------------------------------------------------- export


def _naive(at: str) -> datetime:
    """A time of the record as naive UTC, as a ClickHouse `DateTime` column takes it."""
    return to_naive_utc(datetime.fromisoformat(at))


def _at(value: str | datetime) -> datetime:
    """A time ClickHouse returned, or an operator's ISO 8601 time, as aware UTC: one with
    no offset is UTC."""
    return as_aware_utc(value if isinstance(value, datetime) else datetime.fromisoformat(value))


def _when(value: str | datetime) -> str:
    """A time ClickHouse returned (UTC), as ISO 8601 with its offset."""
    return _at(value).isoformat()


async def _deployment_id(ch: Any) -> str:
    from server.core.pg_profile import recorded_authority

    recorded = await recorded_authority(ch)
    return str(recorded["deployment_id"]) if recorded else ""


async def _entries(
    ch: Any,
    erasures: list[dict[str, Any]],
    kept: Callable[[str], bool],
    late: list[dict[str, Any]],
) -> AsyncIterator[dict[str, Any]]:
    from server.core.ch_stream import stream_rows
    from server.erasure.app.label_reach import PLAN_KEY
    from server.erasure.domain.receipts import (
        key_of,
        pinned_address_hashes,
        pinned_naming_hashes,
        pinned_person_hashes,
        pinned_spelling_hashes,
    )
    from server.memory.domain.delete_marks import DELETED_LABEL_TRACE as unserved
    from server.memory.domain.delete_marks import RESTORE_CARRY_TRACE, WITHDRAW_VERSION_TRACE
    from server.memory.domain.expire_reasons import SWEEP_REASON_PREFIX

    for o in await ch.query_all(_ORGS):
        if not kept(org := str(o["org"])):
            continue
        async for r in stream_rows(ch, _REFUSALS, {"org": org}):
            at = r.pop("created_at")
            yield {"kind": "refusal", "at": _when(at), "org": org, **r}
        marks = {
            "org": org,
            "sweep": SWEEP_REASON_PREFIX,
            "carried": RESTORE_CARRY_TRACE,
            "withdrawn": WITHDRAW_VERSION_TRACE,
        }
        for deletes in (stream_rows(ch, _DELETES, marks), _named_deletes(ch, marks)):
            async for entry in _proofs(ch, org, deletes):
                yield entry
        async for entry in _proofs(ch, org, _unhashed(ch, org)):
            yield entry
        async for r in stream_rows(ch, _UNSERVED_DELETES, {"org": org, "unserved": unserved}):
            yield {"kind": UNSERVED, "at": _when(r.pop("tombstoned_at")), "org": org, **r}
        async for entry in _redaction_entries(ch, org):
            yield entry
    async for r in stream_rows(ch, _BLACKLIST, {}):
        if kept(r["org"]):
            yield {"kind": "blacklist", "at": _when(r.pop("created_at")), **r}
    for r in erasures:  # each completed: the export refused an unfinished one
        left = (
            "status",
            "completed_at",
            "verified_at",
            "census_at",
            "run_from",
            "first_at",
            "detail",
        )
        scope = {c: v for c, v in r.items() if c not in left}
        scope["requested_at"] = _when(r["requested_at"])
        if r["scope_type"] == "user_id":
            # The person hashes its saga pinned, which key its steps and its census, an
            # empty list too, and the hashes of the spellings its steps keyed and of the
            # addresses among them, which the apply compares with the copy's directory;
            # None for an older build's saga, which pinned none.
            scope["person_hashes"] = pinned_person_hashes(r)
            scope["spelling_hashes"] = pinned_spelling_hashes(r)
            scope["address_hashes"] = pinned_address_hashes(r)
            scope["naming_hashes"] = pinned_naming_hashes(r)
        if r["scope_type"] in ("namespace", "namespace_list"):
            # What its requester could erase of the rows other namespaces hold labelled with
            # an erased name, decided at the request; None for a saga that reached none, an
            # older build's or a repository removal's (`erase_namespaces_detached`).
            scope[PLAN_KEY] = key_of(str(r.get("detail") or ""), PLAN_KEY)
        if r["scope_type"] == "session":
            # The census of its last run found the session empty then: its deletes' bound.
            scope["verified_at"] = _when(r["verified_at"]) if r["verified_at"] else ""
            # And the latest start of a run it completed: its deletes came after it.
            scope["run_from"] = _when(r["run_from"]) if r.get("run_from") else ""
        else:
            # Its first completion, from which its scope wrote unfenced (`_first_completion`).
            scope["first_at"] = _when(r.get("first_at") or r["completed_at"])
        yield {"kind": "erasure", "at": _when(r["completed_at"]), **scope}
    async for r in stream_rows(ch, _ENDED_GRANTS, {}):
        if kept(r["org"]):
            yield {"kind": "grant_revoke", "at": _when(r.pop("ended_at")), **r}
    for entry in late:  # the erasures it does not carry (`_late_erasures`)
        yield entry


async def _redaction_entries(ch: Any, org: str) -> AsyncIterator[dict[str, Any]]:
    """The redaction entries of `org`, an earlier apply's kept heads among them, in the
    order the reads give them, each read to its end first (`_spooled`), so an entry's reads
    of its key run as it is given. A key's first entry names the shared copies of the key
    that hold the scrubbed value (`_scrubbed_shared`), those the store holds unscrubbed
    (`_KEPT_SHARED`) and the change request rows it holds on the key (`_held_requests`), which its
    redactions left, and its first of a version a typed record may copy the key's history
    in the store (`_key_history`): the apply reads them before the steps. An entry whose
    store's head may serve the version's
    value, or of a version a typed record may copy, carries the ids of the store's records
    of the key that a redaction of the version keeps (`_kept_records`)."""
    from server.core.ch_stream import stream_rows
    from server.memory.app.curation import REASON_MAX, REDACTED_BY_MAX
    from server.memory.domain.expire_reasons import (
        ANONYMIZED_REASON,
        ANONYMIZED_SHA,
        ANONYMIZED_STORED,
    )
    from server.memory.domain.promotion_source import promotion_source
    from server.memory.store.redaction import QUOTES_DIGEST, TERMS_DIGEST
    from server.memory.store.sql import SERVED_VALUE

    params = {
        "org": org,
        "anonymized": ANONYMIZED_REASON,
        "anonymized_sha": ANONYMIZED_SHA,
        "anonymized_value": ANONYMIZED_STORED,
        "by_max": REDACTED_BY_MAX,
        "reason_max": REASON_MAX,
    }
    sql = _REDACTIONS.format(
        served=SERVED_VALUE, quotes=QUOTES_DIGEST, terms=TERMS_DIGEST, ends=_REDACTION_ENDS
    )
    reads: _KeyReads | None = None  # read on the first entry
    named: set[tuple[str, ...]] = set()
    records: dict[tuple[str, ...], list[Any]] = {}
    histories: dict[tuple[str, ...], list[Any]] = {}

    async def carried(entry: dict[str, Any], key: tuple[str, str, str, str]) -> dict[str, Any]:
        nonlocal reads
        namespace = str(entry["namespace"])
        if (namespace, *key) not in named:
            named.add((namespace, *key))
            if reads is None:
                reads = await _key_reads(ch, org)
            source = promotion_source(org, namespace, *key)
            entry |= {
                "shared": reads.copies.get((namespace, source), []),
                "shared_kept": reads.kept.get((namespace, source), []),
                "requests_kept": reads.requests.get(_home_key(entry)[1:], []),
            }
        schemas = entry.get("record_schemas") or []
        if not (entry["head_keeps"] or entry["head_value"] or schemas):
            return entry
        home = _home_key(entry)
        if home not in records:
            records[home] = await _store_records(ch, home)
        history = None
        if schemas:
            if home not in histories:
                histories[home] = await _key_history(ch, home)
                entry |= {
                    "key_history": [
                        [v.version, v.content_sha256, v.tombstoned, v.redacted]
                        for v in histories[home]
                    ]
                }
            history = histories[home]
        kept = _kept_records(records[home], schemas, history, entry)
        return entry | {"head_records": kept}

    # Those whose key's head is a tombstone that names a row, read once the stream ended:
    # a move's leads to the head it moved to (`_moved_live`).
    moved: list[tuple[dict[str, Any], tuple[_KeyVersion, str]]] = []
    async for r in _spooled(stream_rows(ch, sql, params)):
        to, at = r.pop("moved_to"), r.pop("moved_at")
        if not r["head_sha"] and not r["head_served"] and to:
            moved.append((r, (_key_version(r, at), str(to))))
            continue
        entry, key = _redaction_entry(org, r)
        yield await carried(entry, key)
    moved_heads = await _moved_live(ch, org, [t for _, t in moved])
    for r, (at, _) in moved:
        if (moved_to := moved_heads.get(at)) is not None:
            r |= {"head_sha": moved_to["sha"], "head_served": moved_to["served"]}
            r |= {"head_quotes": moved_to["quotes"], "head_terms": moved_to["terms"]}
        entry, key = _redaction_entry(org, r)
        yield await carried(entry, key)
    heads = _KEPT_HEADS.format(served=SERVED_VALUE, quotes=QUOTES_DIGEST, terms=TERMS_DIGEST)
    async for r in _spooled(stream_rows(ch, heads, {"org": org, "reason": KEPT_REASON})):
        key = _record_key(r)
        yield await carried(_kept_head_entry(org, r), key)


class _KeyReads(NamedTuple):
    """What the export reads once of `org` for the first redaction entry of each key: the
    shared copies that hold the scrubbed value and the others the store holds, by namespace
    and source (`_scrubbed_shared`, `_KEPT_SHARED`), and the change request rows the store
    holds, by namespace and key (`_held_requests`)."""

    copies: dict[tuple[str, str], list[list[Any]]]
    kept: dict[tuple[str, str], list[list[Any]]]
    requests: dict[tuple[str, ...], list[list[Any]]]


async def _key_reads(ch: Any, org: str) -> _KeyReads:
    """`_KeyReads` of `org`."""
    from server.memory.store.redaction import REDACTED_VALUE

    kept: dict[tuple[str, str], list[list[Any]]] = {}
    for r in await ch.query_all(_KEPT_SHARED, params={"org": org, "redacted": REDACTED_VALUE}):
        for source in r["promoted_from"]:
            copy = [str(r["memory_key"]), int(r["version"])]
            kept.setdefault((str(r["namespace"]), str(source)), []).append(copy)
    return _KeyReads(await _scrubbed_shared(ch, org), kept, await _held_requests(ch, org))


async def _held_requests(ch: Any, org: str) -> dict[tuple[str, ...], list[list[Any]]]:
    """The change request rows the store holds on each key of `org` a redaction marked or
    an apply kept the head of (`_HELD_REQUESTS`), by the namespace's target and the key,
    under either of its names: its redactions of the key left them, and the apply leaves
    them in the copy (`purge_keys`'s `kept`), as `change_requests.HeldRow` names a row."""
    from server.core import naming
    from server.core.ch_stream import stream_rows
    from server.memory.store.change_requests import ROW_TEXT_SHA

    held: dict[tuple[str, ...], list[list[Any]]] = {}
    sql = _HELD_REQUESTS.replace("{text_sha}", ROW_TEXT_SHA)
    sql = sql.replace("{target}", naming.target_sql())
    async for r in stream_rows(ch, sql, {"org": org}):
        who = (str(r[c]) for c in ("agent", "user_id", "session_id", "memory_key"))
        key = (naming.target_of(str(r["namespace"])), *who)
        row = [str(r["mid"]), str(r["fp"]), str(r["requester"]), str(r["text_sha"])]
        held.setdefault(key, []).append(row)
    return held


def _kept_records(
    records: list[Any], schemas: list[str], history: list[Any] | None, entry: dict[str, Any]
) -> list[str]:
    """The ids of the store's typed records of a key (`records`) that the redaction of the
    entry's version kept. One whose `memory.redact` call ended (`ended_at`) kept every
    record the store still holds: it deleted the version's before its audit row. One
    that may have stopped before them kept those of its record `schemas` that
    `_tied_records` does not tie to the version as the key stood when the call marked it:
    by the versions and the records first stamped by the mark's second, under the newest
    of those versions as the key's head, none where it deletes the key. A record stamped
    after it is a later write's, and stays. Every id, for a version no typed record
    copies, or with no history read."""
    ids = sorted({r.record_id for r in records})
    if entry["ended_at"] or not schemas or not history:
        return ids
    by = _second_end_ns(_at(entry["at"]))
    then = [v for v in history if v.version <= by]
    newest = max(then, key=lambda v: v.version, default=None)
    head = None if newest is None or newest.tombstoned else newest.version
    typed = [r for r in records if r.schema in schemas and r.first_version <= by]
    tied = set(_tied_records(entry, then, [int(entry["version"])], typed, live=head))
    return [i for i in ids if i not in tied]


def _tied_records(
    e: dict[str, Any],
    history: Sequence[Version],
    redacted: Sequence[int],
    records: Sequence[RecordStamp],
    *,
    live: int | None,
) -> list[str]:
    """The typed `records` of the entry's key that a redaction of its version, whose copies
    on the key are the rest of `redacted`, deletes (`records_of_versions`), as
    `curation._purge_kind_records` ties them: every record is stored under the namespace's
    target, whose versions `history` holds, so a version stored in the derived shadow is
    tied by its text alone. A person erasure's scrub of a version of a decision it kept,
    and a source removal's, deleted only those that state the version's text
    (`_stated_only`)."""
    from server.core import naming
    from server.memory.domain.redaction_lineage import is_content_hash, records_of_versions

    namespace, sha = str(e["namespace"]), str(e["sha"])
    apart = naming.target_of(namespace) != namespace
    return records_of_versions(
        history,
        () if apart else redacted,
        records,
        live=live,
        apart_texts=[sha] if apart and is_content_hash(sha) else (),
        stated_only=_stated_only(e),
    )


def _stated_only(e: dict[str, Any]) -> bool:
    """Whether a redaction entry is a person erasure's scrub of a version of a decision it
    kept, or the decision cascade's of a version a source removal purged, which deleted
    only the typed records that state the version's text: each judged every record by its
    own texts and kept the others, one stamped with the version among them. Its mark's
    reason is one `memory.redact` refuses from a caller, read as `loom reconcile` reads it
    (`restore_reconcile.replay_redaction`)."""
    from server.memory.domain.redaction_lineage import STATED_ONLY_REASONS

    return str(e["redaction_reason"]).rpartition("|")[0] in STATED_ONLY_REASONS


def _reason_mark(e: dict[str, Any]) -> str:
    """The store's mark, `reason|actor`, as the entry's `memory.redact` call writes it on
    the rows it scrubs. One that starts with the marker of an `anonymize` expiry names no
    call: each row the expiry stamped keeps it, and a row the call scrubs that no expiry
    stamped stores no reason and no actor, as `loom reconcile` replays it
    (`restore_reconcile.replay_redaction`)."""
    from server.memory.domain.expire_reasons import ANONYMIZED_REASON

    mark = str(e["redaction_reason"])
    return "|" if mark.startswith(ANONYMIZED_REASON) else mark


def _second_end_ns(at: datetime) -> int:
    """The last version stamp (`next_version`'s epoch ns) of `at`'s second."""
    second = int(at.replace(microsecond=0).timestamp())
    return (second + 1) * 1_000_000_000 - 1


async def _scrubbed_shared(ch: Any, org: str) -> dict[tuple[str, str], list[list[Any]]]:
    """The shared copies of `org` that hold the scrubbed value (`_SCRUBBED_SHARED`), by
    namespace and each source they were promoted from: (key, version, next shared version),
    those a redaction scrubbed and a promotion of that value alike. With those an
    apply's history row of a version its copy lacked names (`_APPLY_REDACTED`), and its
    `memory.redact` row of a version its copy held (`_APPLY_SHARED`), which a backup that
    copied the shared tables before the promotion holds no row of, under the store's next
    version, which the copy may lack. Each is bounded by the earliest successor known
    (`earliest_next_shared`): a carried 0, none then, never reaches past a later
    promotion the copy's shared history holds of the copy's key (`shared_key_versions`),
    fresh text promoted since among them."""
    from server.core.ch_stream import stream_rows
    from server.memory.domain.delete_marks import RESTORE_CARRY_TRACE, restore_carry_redaction
    from server.memory.domain.promotion_source import promotion_source
    from server.memory.store.redaction import (
        REDACTED_VALUE,
        earliest_next_shared,
        next_shared_after,
        shared_key_versions,
    )

    by_copy: dict[tuple[str, str], dict[tuple[str, int], int]] = {}
    params = {"org": org, "redacted": REDACTED_VALUE}
    for r in await ch.query_all(_SCRUBBED_SHARED, params=params):
        copy = (str(r["memory_key"]), int(r["version"]))
        for source in r["promoted_from"]:
            by_copy.setdefault((str(r["namespace"]), str(source)), {})[copy] = int(
                r["next_shared_version"]
            )
    carried: list[tuple[tuple[str, str], str, int, int]] = []
    marks = {"org": org, "carried": RESTORE_CARRY_TRACE}
    for r in await ch.query_all(_APPLY_REDACTED, params=marks):
        if (redaction := restore_carry_redaction(str(r["source_trace"]))) is None:
            continue
        key = (str(r[c]) for c in ("agent", "user_id", "session_id", "memory_key"))
        source = (str(r["namespace"]), promotion_source(org, str(r["namespace"]), *key))
        carried.extend((source, str(k), int(v), int(after)) for k, v, after in redaction.shared)
    # The whole audit log's, streamed: a read under the read limit could fail the export.
    async for r in stream_rows(ch, _APPLY_SHARED, {"org": org}):
        source = (str(r["namespace"]), str(r["source"]))
        named = json.loads(r["shared"])  # as `_redacted` wrote it
        carried.extend((source, str(k), int(v), int(after)) for k, v, after in named)
    versions = await shared_key_versions(
        org, {(source[0], k) for source, k, _, _ in carried}, ch=ch
    )
    for source, k, v, after in carried:
        later = next_shared_after(versions.get((source[0], k), []), v)
        copies = by_copy.setdefault(source, {})
        copies[(k, v)] = earliest_next_shared(copies.get((k, v), 0), after, later)
    return {
        source: [[k, v, after] for (k, v), after in sorted(copies.items())]
        for source, copies in by_copy.items()
    }


async def _key_history(ch: Any, home: IdentityKey) -> list[Version]:
    """Every version the store holds of a key under its namespace's target, with its content
    hash, whether it deletes the key and whether a redaction scrubbed it (`key_versions`):
    the stamps a kind's records are matched to (`_tied_records`), which a copy that lacks
    the version lacks too."""
    import server.memory.store as memory_repo

    return sorted(set(await memory_repo.key_versions(home, [], ch=ch)))


def _redaction_entry(
    org: str, r: dict[str, Any]
) -> tuple[dict[str, Any], tuple[str, str, str, str]]:
    """A `_REDACTIONS` row's entry, with its key less its org and namespace
    (`_record_key`), and the record schemas its version's typed records are in, by its
    type and tags, which the entry does not keep, or, for the row an apply wrote of a
    version its copy lacked, which holds neither, as its trace names them
    (`_absent_version`)."""
    from server.memory.app.curation import schemas_of
    from server.memory.domain.delete_marks import restore_carry_redaction

    at, head_sha, head_served = r.pop("redacted_at"), r.pop("head_sha"), r.pop("head_served")
    beside = {"head_quotes": r.pop("head_quotes"), "head_terms": r.pop("head_terms")}
    ended, ended_at, by = r.pop("ended"), r.pop("ended_at"), r.pop("redacted_by")
    typed = str(r.pop("memory_type")), [str(t) for t in r.pop("tags")]
    carried = restore_carry_redaction(str(r.pop("source_trace")))
    schemas = list(schemas_of(*typed) if carried is None else carried.schemas)
    key, label = _record_key(r), _label(r)
    entry = (
        {"kind": "redaction", "at": _when(at), "org": org, **r}
        | label
        | _head_keeps(r["sha"], head_sha, head_served, beside)
        | {"ended_at": _when(ended_at) if ended else "", "head_records": []}
        | {"record_schemas": schemas}
        | ({"redacted_by": str(by)} if ended else {})
    )
    return entry, key


def _label(r: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The `_SERVED_COLUMNS` taken off a removed version's row `r`, as its entry's `label`:
    those that hold something, and no `label` when none does."""
    from server.core import label_scope

    columns = {c: label_scope.HEAD_COLUMNS.get(c, ()) for c in _SERVED_COLUMNS}
    held = {c: v for c, v in label_scope.carried(r, columns).items() if v}
    for c in _SERVED_COLUMNS:
        r.pop(c, None)
    return {"label": held} if held else {}


def _delete_entry(
    org: str, r: dict[str, Any], proven: bool, *, cleared: bool = False
) -> dict[str, Any]:
    """A tombstone's `memory_delete` entry. A memory.delete_version names the version it
    checked, and removed no later one: a write it did not see is written again above its
    tombstone (`write_fence`). An apply's tombstone stands for the delete it carried, at
    that delete's version and the time of the last delete of its key, and of the types of
    the rows those deletes removed, each with the version and time of the last that
    removed one of it (`removed_types`), and of the kinds whose records its sweeps retired,
    each with the last that did (`swept_types`, none when none did), which its trace names:
    a copy's head of a later one is a rewrite the delete never removed, a row written after
    the delete and before the apply is one too, and the tombstone keeps the type of the
    copy's head; one over a key only clears and sweeps removed names no type, and its own
    time stands for theirs. A sweep's own tombstone names neither: what it retired is read
    from its type (`_removed_types`, `_swept_types`). One only a
    `memory.clear` proves (`cleared`) removed no type: a clear tombstones the row and its
    search rows alone (`bulk_tombstone_scope`), and a procedure's runs, which are the
    key's, stay. One that is not `proven` says so (`_proofs`)."""
    from server.memory.domain.delete_marks import (
        delete_version_checked,
        restore_carry_chunks,
        restore_carry_copied,
        restore_carry_delete,
        restore_carry_head_cleared,
        restore_carry_removed,
        restore_carry_swept,
    )

    at, trace = r.pop("tombstoned_at"), r.pop("source_trace")
    r["checked"] = delete_version_checked(trace)
    if (carried := restore_carry_delete(trace)) is not None:
        r["version"], r["checked"] = carried
    if (chunks := restore_carry_chunks(trace)) is not None:
        whole_by = None if chunks.whole_by is None else _when(chunks.whole_by)
        r["chunks"] = [chunks.checked, whole_by]  # how its deletes retired the key's chunks
    if restore_carry_head_cleared(trace):
        r["head_cleared"] = restore_carry_copied(trace)  # the head a clear removed first
    if (removed := restore_carry_removed(trace)) is not None:
        if removed:
            at = max(d.at for d in removed.values())
        r["removed_types"] = [[t, d.version, _when(d.at)] for t, d in sorted(removed.items())]
        if swept := restore_carry_swept(trace):
            r["swept_types"] = [[t, d.version, _when(d.at)] for t, d in sorted(swept.items())]
    elif cleared:
        r["removed_types"] = []  # a clear removes no type's derived rows (`_removed_types`)
    label = _label(r)
    entry = {"kind": "memory_delete", "at": _when(at), "org": org, **r, **label}
    return entry if proven else entry | {"unproven": True}


def _marked(r: dict[str, Any]) -> bool:
    """Whether a tombstone names the removal that wrote it: a sweep's marker, a
    memory.delete_version's or an apply's trace."""
    from server.memory.domain.delete_marks import delete_version_checked, restore_carry_delete

    trace = str(r["source_trace"])
    return bool(r["swept"]) or any(
        f(trace) is not None for f in (delete_version_checked, restore_carry_delete)
    )


async def _proofs(
    ch: Any, org: str, deletes: AsyncIterator[dict[str, Any]]
) -> AsyncIterator[dict[str, Any]]:
    """The entries of `deletes`, a page at a time, read to their end first (`_spooled`). A
    tombstone that a mark names (`_marked`) is a delete as it is read. Any other one, a
    move's own included, the refusal of its value matched may be an expiry's or a
    supersession's, which keep the value a delete of another key refused: it is a delete
    when a call of its writer's asked for it, a `memory.delete` naming its key under its
    target, whichever name it is stored under (`_called`), at or after its second, or a
    `memory.clear` of a scope that holds its identity whose row names the tombstone's
    second and version (`_cleared`), and is `unproven` otherwise. The audit log's
    retention bounds the calls it holds; a delete no op call made (the extraction's
    forget, a procedure's supersession) has none."""
    page: list[dict[str, Any]] = []
    async for r in _spooled(deletes):
        page.append(r)
        if len(page) == _PROOF_PAGE:
            for entry in await _proved(ch, org, page):
                yield entry
            page = []
    for entry in await _proved(ch, org, page):
        yield entry


async def _spooled(rows: AsyncIterator[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
    """`rows` read to their end into an owner-only temporary file, then given back: a
    streamed response left unread while each page's calls are read would be closed by
    ClickHouse (`http_send_timeout`)."""
    with tempfile.TemporaryFile("w+", encoding="utf-8") as spool:
        async for r in rows:
            spool.write(json.dumps(r, default=str) + "\n")
        spool.seek(0)
        for line in spool:
            yield json.loads(line)


_UserKey = tuple[str, str, str]  # (namespace, user, key)


async def _proved(ch: Any, org: str, page: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`_proofs` of one page, its calls read at once."""
    from server.core import label_scope
    from server.core.naming import target_of
    from server.core.repo_base import query_all_sliced

    asked = [r for r in page if not _marked(r)]
    deletes: dict[_UserKey, list[_Call]] = {}
    cleared: dict[tuple[str, str, str], list[_Clear]] = {}
    if asked:
        named = {
            (target_of(str(r["namespace"])), str(r["user_id"]), str(r["memory_key"])) for r in asked
        }
        params = {"org": org, "keys": sorted(named)}
        for c in await query_all_sliced(ch, _DELETE_CALLS, params, "keys"):
            key = (str(c["namespace"]), str(c["user_id"]), str(c["memory_key"]))
            who = (str(c["agent"]), str(c["session_id"]))
            deletes.setdefault(key, []).extend(_answer(*who, *a) for a in c["calls"])
        params = {"org": org, "namespaces": sorted({str(r["namespace"]) for r in asked})}
        for c in await query_all_sliced(ch, _CLEAR_CALLS, params, "namespaces"):
            scope = (str(c["namespace"]), str(c["user_id"]), str(c["agent"]))
            made = (_Clear(_at(ts), int(at), int(v)) for ts, at, v in c["calls"])
            cleared.setdefault(scope, []).extend(made)
    kept = await _kept_calls(ch, org, asked)

    def called(r: dict[str, Any], named_only: bool) -> str:
        """The op whose call asked for the tombstone, "memory.delete" or "memory.clear";
        '' for none."""
        at = _at(r["tombstoned_at"])
        ns, user, agent = str(r["namespace"]), str(r["user_id"]), str(r["agent"])
        key: _UserKey = (target_of(ns), user, str(r["memory_key"]))
        if _called(r, at, deletes.get(key, []), named_only=named_only):
            return "memory.delete"
        tombstone = (int(r["version"]), agent, str(r["session_id"]))
        # A call need not name the user of a kept version it removed; of any other row it does.
        if label_scope.holds_kept(r.get("input_namespaces") or ()) and any(
            c >= at and t == tombstone for c, t in kept.get((key[0], key[2]), [])
        ):
            return "memory.delete"
        calls = [c for u in ("*", user) for a in ("*", agent) for c in cleared.get((ns, u, a), [])]
        return "memory.clear" if not named_only and any(_cleared(r, at, c) for c in calls) else ""

    # A redacted tombstone of a hashed value that no refusal holds (`_unhashed`) is a
    # delete only when a call's row names it: any other is left out, not named unproven.
    entries = []
    for r in page:
        named_only = bool(r.pop("named_only", False))
        op = "" if _marked(r) else called(r, named_only)
        proven = _marked(r) or bool(op)
        if proven or not named_only:
            entries.append(_delete_entry(org, r, proven, cleared=op == "memory.clear"))
        elif called(r, False):
            print(
                f"loom restore-carry: left out the tombstone of {org}/{r['namespace']} "
                f"{r['memory_id']} v{r['version']}: a redaction replaced its value, and only "
                "a clear or a call whose row names no row asked for it; delete its key in the "
                "copy if its writer did",
                file=sys.stderr,
            )
    return entries


_Tombstoned = tuple[int, str, str]  # (version, agent, session) of a delete's tombstone


async def _kept_calls(
    ch: Any, org: str, asked: list[dict[str, Any]]
) -> dict[tuple[str, str], list[tuple[datetime, _Tombstoned]]]:
    """The tombstones the `memory.delete` calls of each kept version's key among `asked`
    name, by that key under its target, each with its call's time (`_KEPT_CALLS`)."""
    from server.core import label_scope
    from server.core.naming import target_of
    from server.core.repo_base import query_all_sliced

    named = {
        (target_of(str(r["namespace"])), str(r["memory_key"]))
        for r in asked
        if label_scope.holds_kept(r.get("input_namespaces") or ())
    }
    if not named:
        return {}
    rows = await query_all_sliced(ch, _KEPT_CALLS, {"org": org, "keys": sorted(named)}, "keys")
    return {
        (str(c["namespace"]), str(c["memory_key"])): [
            (_at(ts), (int(v), str(agent), str(session))) for ts, v, agent, session in c["calls"]
        ]
        for c in rows
    }


class _Clear(NamedTuple):
    """A `memory.clear` call of a scope: the time of its audit row, and the second, in
    Unix seconds, and the version its tombstones carry, 0 when its row names none (an
    older build's, or one under Postgres)."""

    last: datetime
    at: int
    version: int


def _cleared(r: dict[str, Any], at: datetime, c: _Clear) -> bool:
    """Whether the clear `c` wrote the tombstone `r`, made at `at`: its row from then on
    names `r`'s second and a version `r`'s is, or one below it, as each of its tombstones
    is (`bulk_tombstone_scope`). A clear reads its scope's heads at its start and
    tombstones only those below its version: a tombstone of a later write, an expiry's
    while it ran among them, is not its own, and its row, once it ended, proves none."""
    second = int(at.timestamp())
    return c.last >= at and c.at == second and c.version <= int(r["version"]) <= c.version + 1


class _Call(NamedTuple):
    """A `memory.delete` call of a key: its agent and session, the time of its audit row,
    whether that row names its answer (an older build's names none), and the tombstone it
    wrote, or None when it wrote none or names no answer."""

    agent: str
    session: str
    last: datetime
    answered: bool
    removed: _Tombstoned | None


def _answer(
    agent: str,
    session: str,
    ts: Any,
    answered: Any,
    tombstoned: Any,
    version: Any,
    removed_agent: Any,
    removed_session: Any,
) -> _Call:
    """A `_DELETE_CALLS` call of `agent` and `session`: its time, whether its row names its
    answer, and the tombstone it wrote."""
    removed = (int(version), str(removed_agent), str(removed_session))
    return _Call(
        agent, session, _at(ts), bool(answered), removed if answered and tombstoned else None
    )


def _called(r: dict[str, Any], at: datetime, calls: list[_Call], *, named_only: bool) -> bool:
    """Whether a `memory.delete` call of its key, from the tombstone's second `at` on,
    asked for the tombstone `r`; with `named_only`, one whose row names it. A call removes
    one row at most but the caller's own kept one (`_kept_calls`), under its own agent and
    session or, when those hold none, one of the user's (`handle_memory_delete`), and asked
    for `r` when its audit row names `r`'s version, agent and session, its own included: an
    expiry of a later version may land before the row, and after a clear, writes under the
    clocks' skew can give two identities' tombstones of a key one version. One that names that
    it wrote none asked for none. A row an older build wrote names no answer: its call
    asked for `r` when it ran under `r`'s own agent and session, and which row any other
    one removed, if any, cannot be told: it records its call after it retires what was
    derived from the row, so an expiry may land in between, a retention window may drop the
    history that shows it, and a token whose read scope is its own session reads that
    session alone, which the row does not name."""
    agent, session, version = str(r["agent"]), str(r["session_id"]), int(r["version"])
    return any(
        c.last >= at
        and (
            c.removed == (version, agent, session)
            if c.answered
            else not named_only and (c.agent, c.session) == (agent, session)
        )
        for c in calls
    )


def _record_key(r: dict[str, Any]) -> tuple[str, str, str, str]:
    """A redacted version's key, less its org and namespace: the key its typed records are
    read under (`_store_records`). The entry keeps it, by which the apply reaches the rows of
    its text the key holds in a copy that lacks the version (`_absent_version`)."""
    return (str(r["agent"]), str(r["user_id"]), str(r["session_id"]), str(r["memory_key"]))


async def _store_records(ch: Any, home: IdentityKey) -> list[RecordStamp]:
    """The typed records of every kind the store holds of a key under its namespace's
    target, where each is stored whatever name its row is under, a decision's, a
    requirement's, a hypothesis's or an experiment's (`kind_records`): a redaction of a
    version deleted the version's and kept the live head's, which a pin copies forward,
    so those a copy holds of the version that the redaction did not keep are the deleted
    ones (`_kept_records`, `_records_dropped`)."""
    import server.memory.store as memory_repo
    from server.memory.domain.record_kinds import KINDS

    schemas = sorted({spec.schema for spec in KINDS.values()})
    return list(await memory_repo.kind_records(home, schemas, ch=ch))


def _kept_head_entry(org: str, r: dict[str, Any]) -> dict[str, Any]:
    """A head an earlier apply kept with what it cleared beside the value, as a redaction
    of that version whose store's head is itself: a copy whose head the version is keeps
    its value and loses what it holds beside it otherwise; one that holds it below
    another head scrubs it, as the store's first redaction of it did."""
    at, sha = _when(r.pop("redacted_at")), r.pop("sha")
    beside = {"head_quotes": r.pop("head_quotes"), "head_terms": r.pop("head_terms")}
    keeps = _head_keeps(sha, sha, r.pop("head_served"), beside)
    label, r["memory_id"] = _label(r), str(r["memory_id"])
    entry = {"kind": "redaction", "at": at, "org": org, **r, **label}
    return entry | {"sha": sha} | keeps | {"ended_at": at, "head_records": []}


def _value_sha(served: str) -> str:
    """The hash of a value as `SERVED_VALUE` reads it, as a refusal fingerprint holds it."""
    from server.core.hashing import served_row_value, sha256_value

    return sha256_value(served_row_value({"value": served}))


def _head_keeps(
    sha: str, head_sha: str, head_served: str, beside: dict[str, str]
) -> dict[str, Any]:
    """Whether the store's live head of a redacted version's memory serves the version's
    text: `head_keeps` when both hold a real hash, else `head_value`, the hash of the
    head's served value, which the apply compares with the copy's head ('' for no head):
    a placeholder hash is the same for every text. With either, `beside`, the digests of
    what that head holds beside its value (`head_quotes`, `head_terms`), which the apply
    compares with the copy's head's ('' otherwise)."""
    from server.memory.domain.redaction_lineage import is_content_hash

    if is_content_hash(sha) and is_content_hash(head_sha):
        keeps = {"head_keeps": int(sha == head_sha), "head_value": ""}
    else:
        keeps = {"head_keeps": 0, "head_value": _value_sha(head_served) if head_served else ""}
    serves = keeps["head_keeps"] or keeps["head_value"]
    return keeps | {k: v if serves else "" for k, v in beside.items()}


# A key's version, less its org: namespace, agent, user id, session id, key and version.
_KeyVersion = tuple[str, str, str, str, str, int]


def _key_version(r: dict[str, Any], version: Any) -> _KeyVersion:
    ns, agent, user_id, session_id, key = (str(r[c]) for c in _UNHASHED_KEY)
    return (ns, agent, user_id, session_id, key, int(version))


async def _moves(
    ch: Any, org: str, tombstones: Collection[tuple[_KeyVersion, str]]
) -> set[_KeyVersion]:
    """Which of `tombstones`, each a key, its version and its `duplicate_of`, a move wrote
    of the key it moved: the version below it at the key names another row, or none
    (`_BELOW`). One with no version below tells nothing, and is none."""
    from server.core.repo_base import query_all_sliced

    named = dict(tombstones)
    params = {"org": org, "rows": sorted(named)}
    below = await query_all_sliced(ch, _BELOW, params, "rows")
    return {
        at
        for b in below
        if named.get(at := _key_version(b, b["version"])) not in (None, str(b["below"]))
    }


# A memory id a move named, under the identity it moved in (namespace, agent, user id and
# session id), and the rows that lead on from one that left, or the same id under the one
# identity that holds it when the named one holds no row (`_holders`): each with the hash
# the live head it leads to must serve, '' for none.
_Moved = tuple[str, str, str, str, str]
_Hop = tuple[_Moved, str]


def _moved(r: dict[str, Any], memory_id: Any) -> _Moved:
    """`memory_id` under the identity of row `r`."""
    ns, agent, user_id, session_id = (str(r[c]) for c in _UNHASHED_IDENTITY)
    return (ns, agent, user_id, session_id, str(memory_id))


async def _moved_heads(
    ch: Any, org: str, starts: Collection[_Moved]
) -> dict[_Moved, dict[str, Any]]:
    """The live head each memory id a move named leads to in the store, by the rows of
    that id under the move's identity: one live serves the value there, and a row that
    left names the one it moved to in turn, if it did (`_hops`). An id whose heads hold no
    live row may have left a key a fresh row took since: its last row at each key is read
    from the history too (`_MOVED_LEFT`). A move writes its row under the source's own
    identity (`move._destination_input`), and a namespace restored from another, or into
    itself under another agent, keeps the memory ids under other identities, so the move's
    own identity is read. An id no row of it holds, one a merge or a duplicate's write
    named under another identity, is followed under the one identity that holds it
    (`_holders`). One that leads to no live head, deleted or gone, is left out."""
    from server.core.repo_base import query_all_sliced
    from server.memory.store.redaction import QUOTES_DIGEST, TERMS_DIGEST
    from server.memory.store.sql import SERVED_VALUE

    digests = {"served": SERVED_VALUE, "quotes": QUOTES_DIGEST, "terms": TERMS_DIGEST}
    sql, history = _MOVED_TO.format(**digests), _MOVED_LEFT.format(**digests)
    live: dict[_Moved, dict[str, Any]] = {}
    moved: dict[_Moved, set[_Hop]] = {}
    frontier, seen = set(starts), set(starts)
    while frontier:
        found: dict[_Moved, list[dict[str, Any]]] = {}
        params = {"org": org, "ids": sorted(frontier)}
        for r in await query_all_sliced(ch, sql, params, "ids"):
            found.setdefault(_moved(r, r["mid"]), []).append(r)
        if missing := sorted(a for a in frontier if not any(r["live"] for r in found.get(a, []))):
            params = {"org": org, "ids": missing}
            for r in await query_all_sliced(ch, history, params, "ids"):
                found.setdefault(_moved(r, r["mid"]), []).append(r)
        unheld = [a for a in frontier if a not in found]
        holders = await _holders(ch, org, unheld)
        left: list[tuple[_Moved, dict[str, Any]]] = []
        for at in frontier:
            rows = found.get(at, [])
            if head := next((r for r in rows if r["live"]), None):
                live[at] = head
            else:
                moved[at] = {(holders[at], "")} if at in holders else set()
                left += [(at, r) for r in rows if r["moved_to"]]
        for at, hop in await _hops(ch, org, left):
            moved[at].add(hop)
        frontier = {to for hops in moved.values() for to, _ in hops} - seen
        seen |= frontier

    def lead(at: _Moved, path: set[_Moved], need: frozenset[str]) -> dict[str, Any] | None:
        """The live head `at` leads to that serves every hash in `need`, or None."""
        if at in live:
            return live[at] if need <= {str(live[at]["sha"])} else None
        hops = ((to, need | ({n} - {""})) for to, n in moved.get(at, ()) if to not in path)
        return next((h for to, n in hops if (h := lead(to, path | {to}, n)) is not None), None)

    return {at: head for at in starts if (head := lead(at, {at}, frozenset())) is not None}


async def _holders(ch: Any, org: str, unheld: list[_Moved]) -> dict[_Moved, _Moved]:
    """Each of `unheld`, ids no row of the identity it was named under holds, under the
    one other identity whose rows, a head or any version, hold it, which the chain is
    followed under (`_moved_heads`). A move whose write merged into another row names
    that row (`move._destination_id`), and a duplicate names its canonical, either under
    another agent, session or user whose rows the write's conflict scope reaches. An id
    two identities hold, as in a namespace restored into itself under another agent, gets
    none: no row tells which one was named, and the chain ends there."""
    from server.core.repo_base import query_all_sliced

    params = {"org": org, "ids": sorted({(at[0], at[4]) for at in unheld})}
    held: dict[tuple[str, str], set[_Moved]] = {}
    for r in await query_all_sliced(ch, _HOLDERS, params, "ids"):
        held.setdefault((str(r["namespace"]), str(r["mid"])), set()).add(_moved(r, r["mid"]))
    holders: dict[_Moved, _Moved] = {}
    for at in unheld:
        if len(ids := held.get((at[0], at[4]), set())) == 1:
            (holders[at],) = ids
    return holders


async def _hops(
    ch: Any, org: str, left: list[tuple[_Moved, dict[str, Any]]]
) -> list[tuple[_Moved, _Hop]]:
    """The row each of `left`, rows that left the store's heads, names (`duplicate_of`),
    under the row's own identity, with the hash the live head it leads to must serve. A
    move's own tombstone (`_moves`) needs none: the value moved on, and what the row it
    went to holds since is a write a restore loses. Any other, a delete of a duplicate or
    of a redirect a move left, which nothing stored tells apart, its own value's: a
    duplicate holds a value of its own, which the head it names need not serve. One that
    holds no hash of its value leads nowhere. Each is read under the row's own identity,
    and under another only when none of its own holds the id (`_holders`)."""
    from server.memory.domain.redaction_lineage import is_content_hash

    gone = [(_key_version(r, r["version"]), str(r["moved_to"])) for _, r in left if r["gone"]]
    moves = await _moves(ch, org, gone) if gone else set()
    hops = []
    for at, r in left:
        move = bool(r["gone"]) and _key_version(r, r["version"]) in moves
        need = "" if move else str(r["sha"])
        if move or is_content_hash(need):
            hops.append((at, (_moved(r, r["moved_to"]), need)))
    return hops


async def _moved_live(
    ch: Any, org: str, tombstones: Collection[tuple[_KeyVersion, str]]
) -> dict[_KeyVersion, dict[str, Any]]:
    """Of `tombstones`, each a key, its version and its `duplicate_of`, those a move wrote
    of the key it moved (`_moves`) to a row that leads to a live head the store still
    serves (`_moved_heads`), each with that head: that move removed nothing, so a copy
    from before it keeps the key, whatever value it holds there. A delete of a duplicate,
    a redirect's included, whatever its status since, carries the row's own
    `duplicate_of`: it is no move."""
    if not tombstones:
        return {}
    moves = await _moves(ch, org, tombstones)
    named = dict(tombstones)
    starts = {at: (*at[:4], named[at]) for at in moves}
    heads = await _moved_heads(ch, org, set(starts.values())) if starts else {}
    return {at: head for at, to in starts.items() if (head := heads.get(to)) is not None}


async def _named_deletes(ch: Any, marks: dict[str, str]) -> AsyncIterator[dict[str, Any]]:
    """The tombstones `_NAMED_DELETES` reads, which name another row, a page at a time,
    less those a move wrote to a row that leads to a live head (`_moved_live`), which are
    no delete."""
    after: tuple[str | int, ...] = ("", "", "", "", "", 0)
    while True:
        params = {**marks, "after": after, "page": _NAMED_PAGE}
        page = await ch.query_all(_NAMED_DELETES, params=params)
        named: list[tuple[_KeyVersion, str]] = []
        for r in page:
            named.append((_key_version(r, r["version"]), str(r.pop("moved_to"))))
        live = await _moved_live(ch, marks["org"], named)
        for r, (at, _) in zip(page, named, strict=True):
            if at not in live:
                yield r
        if len(page) < _NAMED_PAGE:
            return
        after = named[-1][0]


async def _unhashed(ch: Any, org: str) -> AsyncIterator[dict[str, Any]]:
    """The tombstones `_UNHASHED` reads whose served value a point refusal of its own
    identity holds, or whose value a redaction replaced, a page at a time, each page's
    refusals read once the page is read. A redacted one cannot tell its value: it is
    matched whatever its value, and needs a call as any other (`_proofs`), a hashed one a
    call whose row names it (`named_only`). Neither is one a move wrote to a row that
    leads to a live head in the store (`_moved_live`), which removed nothing."""
    from server.core.repo_base import query_all_sliced
    from server.memory.domain.delete_marks import RESTORE_CARRY_TRACE, WITHDRAW_VERSION_TRACE
    from server.memory.domain.expire_reasons import SWEEP_REASON_PREFIX
    from server.memory.store.sql import SERVED_VALUE

    def key(r: dict[str, Any], served: str) -> tuple[str, ...]:
        return (*(str(r[c]) for c in _UNHASHED_IDENTITY), _value_sha(served))

    sql = _UNHASHED.format(served=SERVED_VALUE)
    after: tuple[str | int, ...] = ("", "", "", "", "", 0)
    while True:
        params = {
            "org": org,
            "after": after,
            "page": _UNHASHED_PAGE,
            "carried": RESTORE_CARRY_TRACE,
            "withdrawn": WITHDRAW_VERSION_TRACE,
            "sweep": SWEEP_REASON_PREFIX,
        }
        page = []
        for r in await ch.query_all(sql, params=params):
            served = r.pop("served")  # the value leaves the row: the record holds none
            page.append((key(r, served), r))
        keys = {"org": org, "keys": [k for k, _ in page]}
        rows = await query_all_sliced(ch, _UNHASHED_HELD, keys, "keys")
        held = {(*(str(h[c]) for c in _UNHASHED_IDENTITY), str(h["digest"])) for h in rows}
        # Those it reads as deletes, less a move's to a live head.
        deletes: list[dict[str, Any]] = []
        named: list[tuple[_KeyVersion, str]] = []
        for k, r in page:
            scrubbed, hidden, to = r.pop("scrubbed"), r.pop("hidden"), str(r.pop("moved_to"))
            if scrubbed or hidden or k in held:
                deletes.append(r | {"named_only": True} if hidden else r)
                named.append((_key_version(r, r["version"]), to))
        kept = await _moved_live(ch, org, [(at, to) for at, to in named if to])
        for r, (at, _) in zip(deletes, named, strict=True):
            if at not in kept:
                yield {**r, "memory_id": str(r["memory_id"])}
        if len(page) < _UNHASHED_PAGE:
            return
        last = page[-1][1]
        after = (*(str(last[c]) for c in _UNHASHED_KEY), int(last["version"]))


async def _session_erasures(
    ch: Any, held: list[dict[str, Any]], kept: Callable[[str], bool]
) -> list[dict[str, Any]]:
    """The session erasures the ledger read leaves out, as it gives each: the ledger keeps
    a session saga's rows for a reader 6 days (`LIVE_SESSION_ROWS`), its completion's
    audit row as long as the audit log's retention (`sessions_from`). The row names the
    request's time; one an older build wrote names none, and its own time bounds it.
    A session's turns always leave the parts. The ledger's own session erasures take
    their census time from the receipts too: once its parts merge the ledger keeps one
    row of a saga, which a run the recovery worker took over may have written last. Their
    time is the last receipt's when that is later than the ledger's completion: it
    follows its run's census, and stands for it when a receipt names none. So does the
    latest start of a run a receipt names (`run_from`)."""
    from server.core.ch_stream import stream_rows

    read = {str(r["id"]) for r in held}
    sessions = {str(r["id"]): r for r in held if r["scope_type"] == "session"}
    for r in sessions.values():
        r["verified_at"] = r["run_from"] = None
    carried: list[dict[str, Any]] = []
    # The whole audit log, streamed: a read under the read limit could fail the export.
    async for r in stream_rows(ch, _SESSION_ERASURES, {}):
        if (own := sessions.get(str(r["id"]))) is not None:
            own["verified_at"], own["run_from"] = r["verified_at"], r["run_from"]
            ends = (own["completed_at"], r["completed_at"])
            own["completed_at"] = max(_at(t) for t in ends if t)
        if str(r["id"]) in read or not kept(str(r["org"])):
            continue
        carried.append(
            {
                "id": str(r["id"]),
                "org": str(r["org"]),
                "scope_type": "session",
                "scope_value": str(r["scope_value"]),
                "purge": True,
                "requester": str(r["requester"]),
                "urgency": "normal",
                "mirror_marked": False,
                "requested_at": min(_at(t) for t in (r["requested_at"], r["first_at"]) if t),
                "status": "completed",
                "completed_at": r["completed_at"],
                "verified_at": r["verified_at"],
                "run_from": r["run_from"],
            }
        )
    return carried


async def _late_erasures(
    ch: Any, held: list[dict[str, Any]], kept: Callable[[str], bool]
) -> list[dict[str, Any]]:
    """The erasures but a session's that the store completed and the ledger read leaves
    out, by their receipts and the ledger rows its TTL has not dropped yet: requested
    before the live ledger, and run since, a failed one with `loom erasure-re-verify
    --resume`. A backup taken before one completed holds rows of its scope that a later
    step deleted, which no entry carries, and the copy's ledger row of it leaves with the
    ledger's TTL a day after the export at most: the record names each by its scope, the
    ledger row's where it has one, and its latest completion."""
    from server.core.ch_stream import stream_rows
    from server.erasure.store.ledger import LIVE_LEDGER

    read = {str(r["id"]): r for r in held}
    late: dict[str, dict[str, Any]] = {}
    stored: dict[str, str] = {}
    for r in await ch.query_all(_LEDGER_LATE.format(live=LIVE_LEDGER)):
        stored[str(r["id"])] = str(r["scope_value"])
        _latest(late, r, read, kept)
    # The whole audit log, streamed: a read under the read limit could fail the export.
    async for r in stream_rows(ch, _RECEIPTS, {}):
        _first_completion(read, r.pop("first_at"), str(r["id"]))
        _latest(late, r, read, kept)
    entries = sorted(late.values(), key=lambda e: e["completed"])
    for e in entries:
        e["scope_value"] = stored.get(e["id"], e["scope_value"])
    return [{"kind": LATE, "at": _when(e.pop("completed")), **e} for e in entries]


def _first_completion(held: dict[str, dict[str, Any]], at: Any, erasure_id: str) -> None:
    """The earliest receipt `at` of an erasure the ledger read holds (`held`) kept as its
    `first_at`, when it is earlier than its ledger row's completion or a receipt read
    before. The ledger keeps a saga's latest row: the recovery worker can run one again
    that it listed failed before a resume completed it, and that run runs only the steps
    the listed row lacked, so its scope's writes from the first completion on may be in a
    copy and in the store, which kept them (`_erasure`)."""
    if (r := held.get(erasure_id)) is None or r["scope_type"] == "session":
        return
    first = min(_at(t) for t in (at, r.get("first_at") or r["completed_at"]))
    r["first_at"] = first


def _latest(
    late: dict[str, dict[str, Any]],
    r: dict[str, Any],
    read: Collection[str],
    kept: Callable[[str], bool],
) -> None:
    """`r`'s completion kept in `late` when it is the latest of its erasure, one the
    ledger read left out (`read`) of an org the export keeps."""
    if (erasure_id := str(r["id"])) in read or not kept(str(r["org"])):
        return
    at = _at(r.pop("last_at"))
    if erasure_id not in late or at > late[erasure_id]["completed"]:
        late[erasure_id] = {"completed": at, **{c: str(v) for c, v in r.items()}}


async def _open_sessions(
    ch: Any, held: list[dict[str, Any]], kept: Callable[[str], bool], since: datetime
) -> list[dict[str, Any]]:
    """The session erasures that may have deleted turns with no receipt to carry: each run
    of a session saga writes an `erasure.started` row before any step (`begin_erasure`,
    `run_saga`), and one whose receipt failed until the recovery worker abandoned it, or
    that the ledger dropped unfinished, has no `erasure.completed` row after its last
    start. A start is closed by its own run's receipt, by its own run's failed row once a
    receipt's census is more than the clocks' bound after it, or by a receipt the apply
    wrote in its own process, and another
    request's receipt stands for it only once it deletes no more (`_SESSIONS_OPEN`): a run
    stopped before either row, or paused, stays open, and so does one whose failed row no
    receipt follows. An older build's start names no run, and is also closed by a receipt
    whose census is later than it by more than the erasure ledger's bound on the clocks'
    skew (`LEDGER_CLOCK_MARGIN_S` and a second); so are a saga's when every start of it left
    open is such, by a completed row the ledger read holds whose census is that much later
    than the last start, stored to the second. Each names its org's `state` when the org is
    not active."""
    from server.core import org_names
    from server.core.ch_stream import stream_rows
    from server.erasure.app.ledger_reads import CENSUS_AFTER_START_S
    from server.erasure.domain.ledger_sql import SESSION_RUN_DAYS

    # The export refused an unfinished one: each is completed, by its last run's census.
    census = {str(r["id"]): _at(r["census_at"]) for r in held if r["census_at"]}
    skew = timedelta(seconds=CENSUS_AFTER_START_S)

    def closed(r: dict[str, Any]) -> bool:
        done = census.get(str(r["id"]))
        return not r["run_open"] and done is not None and done >= _at(r["last_started"]) + skew

    # A deleted org's sessions go with its deletion, which an operator runs again after a
    # restore from before it, and no request may name the org to close one. Read from the
    # store, whatever this process's auth settings.
    states = {str(r["org"]): str(r["state"]) for r in await ch.query_all(_ORG_STATES)}
    params = {
        "since": to_naive_utc(since),
        "run_days": SESSION_RUN_DAYS,
        "skew": CENSUS_AFTER_START_S,
    }
    return [
        {**r, "state": states.get(str(r["org"]))}
        async for r in stream_rows(ch, _SESSIONS_OPEN, params)
        if not closed(r)
        and kept(str(r["org"]))
        and states.get(str(r["org"])) not in org_names.RETIRED
    ]


async def _audit_record(ch: Any) -> tuple[int, list[audit_retention.Note]] | None:
    """The days the audit log's installed TTL keeps a row (0 for good) and its record of
    its retention changes (`audit_retention`), or None when its TTL cannot be read or is
    not one the reconcile pass composes: its TTL, not a setting, decides what it holds."""
    from server.storage import audit_retention

    installed = await audit_retention.installed_days(ch)
    return None if installed is None else (installed, await audit_retention.notes(ch))


async def _starts_from(ch: Any, record: tuple[int, list[audit_retention.Note]]) -> datetime:
    """From where the open session starts are read: where the audit log holds every row,
    since an older one may be dropped at any merge. A record not whole tells nothing:
    every start the log still holds is read, and one whose receipt left first is named
    too."""
    from server.storage import audit_retention

    audited, changes = record
    at = await audit_retention.server_now(ch)
    if not audit_retention.whole(changes, at):
        return UNIX_EPOCH
    return audit_retention.kept_from(changes, audited, at)


async def _receipts_from(ch: Any, commands_stopped: datetime | None) -> datetime | None:
    """From when no saga runs that may have written its receipt best effort: the last beat
    of a process that may have (`_BEST_EFFORT_BEAT`; the leader keeps the newest beat of
    each schema version for good, `instances._prune`), plus how long it may have taken
    requests after it, a live window while its beats failed, then its shutdown drain; or
    when the receipts' migration was applied, when that is later: a process of an older
    build that ran on after it beat after it too; or when the last `loom` command of such a
    build stopped, `commands_stopped`, when that is later. A command beats into no row, and
    one that resumes an erasure (`erasure-re-verify --resume`) runs its saga in its own
    process. None when a process of such a build beat and `commands_stopped` is not given:
    only the operator knows when those commands stopped. A session such a saga erased may
    have neither row once the ledger drops the saga, and another erasure it completed no
    receipt, which names one requested before the ledger the export reads. One it
    requested that this build runs again writes its start row first (`saga.run_saga`),
    and its receipt before its completed row."""
    from server.core import instances
    from server.erasure.app.saga import RECEIPTS_MIGRATION

    # The ledger's rows do not narrow it: a saga resumed days after its request (the
    # recovery worker after an outage, `erasure-re-verify --resume`) completes after a
    # point the ledger no longer reaches by the export.
    params = {"receipts": RECEIPTS_MIGRATION, "receipts_file": f"{RECEIPTS_MIGRATION:03d}_"}
    row = await ch.query_one(_BEST_EFFORT_BEAT, params)
    if row is None:
        raise ValueError("loom.instances returned no row")
    if int(row["newest_ms"]) and commands_stopped is None:
        return None
    after = instances.live_window_s() + instances.SHUTDOWN_DRAIN_BUDGET_S
    beat = UNIX_EPOCH + timedelta(milliseconds=int(row["newest_ms"]), seconds=after)
    applied = UNIX_EPOCH + timedelta(seconds=int(row["applied_s"]))
    return max(beat, applied, commands_stopped or UNIX_EPOCH)


async def _commands_unnamed(ch: Any, commands_stopped: datetime | None) -> str:
    """Why the export refuses before its scans when `_receipts_from` must be told when the
    last command of an older build stopped, or ''."""
    if commands_stopped is not None or await _receipts_from(ch, None) is not None:
        return ""
    return (
        "a process of a build before the erasure receipts' migration beat into the store, "
        "and a `loom` command of such a build, which beats into no row, may have resumed "
        "an erasure since and written its receipt best effort: pass "
        "--older-commands-stopped with when the last one stopped, or when the last server "
        "of such a build stopped when no such command ran after it"
    )


def _start_line(r: dict[str, Any]) -> str:
    """The export's refusal's line for one open session start, its org's state with it,
    and from when a receipt of its session closes it."""
    from server.erasure.domain.ledger_sql import SESSION_RUN_DAYS

    org = f"{r['org']} {r['state']}" if r["state"] else r["org"]
    started, last = _when(r["started_at"]), _when(r["last_started"])
    closed = datetime.fromisoformat(last) + timedelta(days=SESSION_RUN_DAYS)
    again = f", last run {last}" if last != started else ""
    return (
        f"{r['id']} ({org} {r['scope_value']}, started {started}{again}, closed by a receipt "
        f"from {closed.isoformat()})"
    )


def _created(out: Path) -> TextIO:
    """`out`, created for writing by its owner alone; an existing path is refused."""
    return os.fdopen(os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w")


async def export(
    ch: Any,
    out: Path,
    *,
    orgs: Collection[str] | None = None,
    commands_stopped: datetime | None = None,
) -> int:
    """The export's body: the record written to `out`; returns the exit code. `orgs`
    keeps the entries of those orgs alone, for a test that shares its store; a restore
    needs every org's, global patterns included. `commands_stopped` is when the last
    command of a build before the receipts' migration stopped (`_receipts_from`). Its
    reads are decision statements: a short answer leaves a removal out of the record."""
    from server.core.ch import decision_reads, sequential_reads
    from server.core.ch_stream import stream_rows
    from server.core.shielded import in_thread
    from server.erasure.domain.ledger_sql import LIVE_LEDGER_DAYS, SESSION_RUN_DAYS
    from server.erasure.store.ledger import LIVE_LEDGER
    from server.storage import audit_retention

    def kept(org: str) -> bool:
        return orgs is None or org in orgs

    with sequential_reads(), decision_reads():
        # `loom reconcile` carries the removals under Postgres or a journal store (for a
        # caller past the command's refusal); a removal made between the export and the
        # stop would be lost with the restore.
        if why := (
            _reconciled() or await _workers_ran(ch) or await _commands_unnamed(ch, commands_stopped)
        ):
            print(f"loom restore-carry: refused: {why}", file=sys.stderr)
            return 2
        ledger = f"{_ERASURES}{LIVE_LEDGER} ORDER BY requested_at"
        erasures = [r async for r in stream_rows(ch, ledger, {}) if kept(r["org"])]
        # An erasure that has not completed, abandoned ones included, may have recorded
        # its refusals and not its deletes, and a copy from before its request holds no
        # ledger row to finish it from.
        if open_ := [r for r in erasures if r["status"] != "completed"]:
            listed = ", ".join(
                f"{r['id']} ({r['org']} {r['scope_type']}, {r['status']})" for r in open_
            )
            print(
                f"loom restore-carry: refused: erasures have not completed: {listed}. Start "
                "the deployment until the recovery worker completes a queued or running one, "
                "run a failed one with `loom erasure-re-verify --resume` until it completes, "
                "then stop it and export again",
                file=sys.stderr,
            )
            return 2
        now = datetime.now(UTC)
        if (record := await _audit_record(ch)) is None:
            print(
                "loom restore-carry: refused: the audit log's TTL could not be read, or is "
                "not one Loom composes (a delete `ts + N days` and moves): run it again, or "
                "start the deployment until its retention reconcile pass installs its own",
                file=sys.stderr,
            )
            return 2
        audited, changes = record
        if open_ := await _open_sessions(ch, erasures, kept, await _starts_from(ch, record)):
            listed = ", ".join(_start_line(r) for r in open_)
            print(
                "loom restore-carry: refused: session erasures have a start that neither "
                "the erasure.completed audit row of its own run, its erasure.failed row "
                "followed by a receipt whose census is more than a minute after it, nor a "
                "receipt the apply wrote in its own process closes (an older build's start, "
                "which names no run, also closes by a later census): "
                f"{listed}. "
                "Start the deployment, resume a suspended org, send `erasure.request` for "
                "each session again until it completes from the time named on, when the "
                "started saga deletes no more (for one that completed, it also removes the "
                "turns written to the session since), then stop the deployment and export "
                "again",
                file=sys.stderr,
            )
            return 2
        erasures += await _session_erasures(ch, erasures, kept)
        late = await _late_erasures(ch, erasures, kept)
        # The ledger's window and the audit log's retention run on the server's clock: a
        # time read after every scan is no earlier than any scan's start.
        read = await audit_retention.server_now(ch)
        bound = audit_retention.held_from(changes, audited, read)
        # A saga whose start row the retention may have dropped, and whose receipt never
        # landed, may have deleted until `SESSION_RUN_DAYS` after the bound.
        run_on = timedelta(days=SESSION_RUN_DAYS)
        sessions_from = bound + run_on
        # Read last, as the bounds above: a beat that lands meanwhile counts, and one of an
        # older build first seen now bounds the record's erasures at this read.
        receipts_from = await _receipts_from(ch, commands_stopped) or read
        header = {
            "format": FORMAT,
            "version": VERSION,
            "deployment_id": await _deployment_id(ch),
            "exported_at": now.isoformat(),
            "erasures_from": (read - timedelta(days=LIVE_LEDGER_DAYS)).isoformat(),
            "sessions_from": sessions_from.isoformat(),
            "receipts_from": receipts_from.isoformat(),
        }
        try:
            f = _created(out)
        except FileExistsError:
            print(f"loom restore-carry: refused: {out} exists; name a new file", file=sys.stderr)
            return 2
        except OSError as e:
            print(f"loom restore-carry: refused: {out}: {e.strerror}", file=sys.stderr)
            return 2
        counts: Counter[str] = Counter()
        try:
            with f:
                f.write(json.dumps(header) + "\n")
                async for entry in _entries(ch, erasures, kept, late):
                    f.write(json.dumps(entry, default=str) + "\n")
                    counts[entry["kind"]] += 1
                # Its last line: a record cut off before it is refused.
                f.write(json.dumps({"kind": END, "entries": counts.total()}) + "\n")
        except BaseException:
            await in_thread(out.unlink, missing_ok=True)  # never a partial record
            raise
    shown = ", ".join(f"{kind} {counts[kind]}" for kind in (*(step.kind for step in _STEPS), LATE))
    print(f"wrote {out}: {shown}")
    return 0


# --------------------------------------------------------------------------- apply


def _checked(path: Path) -> dict[str, Any]:
    """The record's header, once every line of it reads and its end line counts its
    entries: ValueError names the first line that does not, before anything is issued."""
    kinds = {step.kind for step in _STEPS} | {LATE}
    with path.open() as f:
        try:
            header = json.loads(f.readline())
        except ValueError:
            header = None
        if not isinstance(header, dict) or header.get("format") != FORMAT:
            raise ValueError(f"{path} is not a record `loom restore-carry export` wrote")
        if header.get("version") != VERSION:
            raise ValueError(
                f"{path} is of format version {header.get('version')!r}, not {VERSION}"
            )
        try:
            _instant(header, "erasures_from", f"{path}:1")
            _sessions_from(header, f"{path}:1")
            _instant(header, "receipts_from", f"{path}:1")
            _instant(header, "exported_at", f"{path}:1")
            if not isinstance(header["deployment_id"], str):
                raise TypeError("deployment_id")
        except (KeyError, TypeError):
            raise ValueError(f"{path}:1 is not the header of a record") from None
        n, entries, last = 1, 0, None
        for n, line in enumerate(f, start=2):
            try:
                last = json.loads(line)
                if last["kind"] != END:
                    if last["kind"] not in kinds:
                        raise ValueError(last["kind"])
                    _instant(last, "at", "")
                    entries += 1
            except (ValueError, KeyError, TypeError):
                raise ValueError(f"{path}:{n} is not an entry of the record") from None
    if not isinstance(last, dict) or last["kind"] != END:
        raise ValueError(f"{path} ends at line {n} without its end line: export again")
    if last.get("entries") != entries:
        raise ValueError(
            f"{path}'s end line counts {last.get('entries')!r} entries, the file holds "
            f"{entries}: export again"
        )
    return header


def _sessions_from(header: dict[str, Any], where: str) -> datetime:
    """From when the record holds the session erasures the ledger no longer does."""
    return _instant(header, "sessions_from", where)


def _instant(line: dict[str, Any], field: str, where: str) -> datetime:
    """`line[field]`, a time with its offset, or ValueError."""
    at = datetime.fromisoformat(str(line[field]))
    if at.tzinfo is None:
        raise ValueError(f"{where} {field} carries no offset")
    return at


def _read(path: Path, kind: str) -> Iterator[dict[str, Any]]:
    """The record's entries of `kind`, in the order it holds them."""
    for _, entry in _numbered(path, kind):
        yield entry


def _numbered(path: Path, kind: str) -> Iterator[tuple[int, dict[str, Any]]]:
    """`_read` with the line number of each entry."""
    with path.open() as f:
        f.readline()
        for n, line in enumerate(f, start=2):
            if (entry := json.loads(line))["kind"] == kind:
                yield n, entry


def _deletes_in_time(path: Path) -> Iterator[tuple[int, dict[str, Any]]]:
    """`_numbered` of the record's deletes, in the order the store ran them: the file holds
    three reads of them one after another (`_entries`), and a delete judges the summaries
    of its key by the sources that live when it runs."""
    places: list[tuple[datetime, int, int, int]] = []
    with path.open("rb") as f:
        f.readline()
        start = f.tell()
        for n, line in enumerate(f, start=2):
            if (entry := json.loads(line))["kind"] == "memory_delete":
                places.append((_at(entry["at"]), int(entry["version"]), n, start))
            start += len(line)
        for _, _, n, start in sorted(places):
            f.seek(start)
            yield n, json.loads(f.readline())


async def _apply_refusal(
    header: dict[str, Any], point: datetime, *, ch: Any, other_deployment: bool, past_window: bool
) -> str:
    """Why the apply may not run, or ''."""
    held = await _deployment_id(ch)
    if header["deployment_id"] != held and not other_deployment:
        return (
            f"the record is of deployment {header['deployment_id']!r}, this store records "
            f"{held or 'none'!r}; for a copy taken before its deployment recorded one, check "
            "it is this deployment's and pass --other-deployment"
        )
    exported = _instant(header, "exported_at", "")
    if point > exported:
        return (
            f"the point {point.isoformat()} is later than the record's export "
            f"({exported.isoformat()}): a backup to restore from is older"
        )
    oldest = _instant(header, "erasures_from", "")
    if point < oldest and not past_window:
        return (
            f"the point {point.isoformat()} is older than the erasures the record holds "
            f"(from {oldest.isoformat()}): the erasure ledger keeps their requests that long. "
            "Pass --past-erasure-window to carry every other kind and name each erasure "
            "requested before then, to send again"
        )
    sessions_from = _sessions_from(header, "")
    if point < sessions_from and not past_window:
        return (
            f"the point {point.isoformat()} is older than the session erasures the record "
            f"holds (from {sessions_from.isoformat()}): the audit log holds their rows from "
            "its retention's bound, a shorter retention's before it was lengthened, or the "
            "first `retention.audit_log_ttl` row that proves its retention (with none younger "
            "than a day, the export), and a session saga deletes for up to 7 days after its "
            "request. Pass "
            "--past-erasure-window to carry every other "
            "kind, then send `erasure.request` again for each session erased since the point"
        )
    receipts_from = _instant(header, "receipts_from", "")
    if point < receipts_from and not past_window:
        return (
            f"the point {point.isoformat()} is older than the last run of a build that "
            "wrote an erasure's receipt best effort, or of a command of one "
            f"({receipts_from.isoformat()}): a session "
            "it erased may have neither audit row, and another erasure it completed, "
            "requested before the record's erasures, no receipt. Pass --past-erasure-window "
            "to carry every other kind, then send `erasure.request` again for each session "
            "erased since the point and each erasure such a build completed since"
        )
    return await _workers_ran(ch)


async def _workers_ran(ch: Any) -> str:
    """Why the deployment may still be running, or ''. A server with its workers off
    reports no pass and still takes writes: its heartbeat counts too."""
    from server.core import instances
    from server.knowledge.store.connected_accounts import restore_workers_recent

    try:
        recent = await restore_workers_recent(ch=ch)
        live = await instances.read_live(ch, all_deployments=True)
    except Exception:  # noqa: BLE001 — workers that cannot be read refuse the command
        return "the workers' last passes or the processes' heartbeats could not be read"
    if recent:
        return (
            "a worker reported a pass within two workers-lease terms "
            "(LOOM_SUPERVISOR_LEASE_TTL_S): stop every server and worker, then run again"
        )
    if live:
        names = ", ".join(sorted(str(r["label"] or r["instance_id"]) for r in live))
        return (
            f"these processes beat within the live window: {names}; stop every server and "
            "worker, then run again"
        )
    return ""


async def apply_record(
    path: Path,
    point: datetime,
    *,
    apply: bool,
    ch: Any,
    backup_end: datetime,
    other_deployment: bool = False,
    past_window: bool = False,
    checkpoints_after_point: bool = False,
    orgs: Collection[str] | None = None,
) -> int:
    """The apply's body; returns its exit code. `backup_end` is when the backup finished.
    `orgs` names the unfinished erasures of those orgs alone that the copy holds and the
    record does not carry, for a test that shares its store (`_unfinished_erasures`)."""
    from server.core.ch import decision_reads, sequential_reads
    from server.erasure.store.ledger import APPLY_ACTOR_PREFIX

    if _refused_for_reconcile():  # a caller past the command's own refusal
        return 2
    try:
        header = _checked(path)
    except (OSError, ValueError) as e:
        print(f"loom restore-carry: refused: {e}", file=sys.stderr)
        return 2
    if backup_end < point:
        print("loom restore-carry: refused: --backup-end is earlier than --point", file=sys.stderr)
        return 2
    if backup_end > _instant(header, "exported_at", ""):
        print(
            "loom restore-carry: refused: --backup-end is later than the record's export "
            f"({header['exported_at']}): check it against the backup's own record, in UTC "
            "when it carries no offset",
            file=sys.stderr,
        )
        return 2
    # Each read is of what the copy holds, and a second run must see the first's writes.
    # Each decides what is issued: a revocation a short answer misses is skipped.
    with sequential_reads(), decision_reads():
        why = await _apply_refusal(
            header, point, ch=ch, other_deployment=other_deployment, past_window=past_window
        )
        if why := why or await _skipped_erasures_held(path, point, ch):
            print(f"loom restore-carry: refused: {why}", file=sys.stderr)
            return 2
        newest, newest_rows = _newest_deletes(path)
        run = _Apply(
            ch,
            apply,
            point,
            actor=f"{APPLY_ACTOR_PREFIX}{header['exported_at']}",
            record=str(header["exported_at"]),
            exported=_instant(header, "exported_at", ""),
            since=_since(point),
            backup_end=backup_end,
            sessions_from=_sessions_from(header, ""),
            receipts_from=_instant(header, "receipts_from", ""),
            newest=newest,
            newest_rows=newest_rows,
            whole=_whole_deletes(path),
            unserved=_unserved_deletes(path),
            kept=_kept_keys(path),
            deleted=_deletes_of_keys(path),
            swept=_swept_of_keys(path),
            chunk_rules=_chunk_rules(path),
            removals=_removals_of_keys(path),
            **_key_carries(path),
            orgs=None if orgs is None else frozenset(orgs),
        )
        return await _apply_run(path, run, checkpoints_after_point)


async def _apply_run(path: Path, run: _Apply, checkpoints_after_point: bool) -> int:
    """`apply_record` once nothing refuses it."""
    from server.code.app.index import repo_registry

    # An erasure checks the code registry, which only a server's boot reads otherwise, and
    # so does the redaction of a version the copy lacks, in the dry run too: the key's live
    # code links are judged by it (`scrub_absent_version`).
    if not await repo_registry.read_registry(run.ch):
        print(
            f"loom restore-carry: refused: {repo_registry.REGISTRY_UNREAD_MESSAGE}",
            file=sys.stderr,
        )
        return 2
    count, named = _uncarried_erasures(path, run)
    uncarried = count + await _unfinished_erasures(path, run, named)
    sessions_left = _uncarried_sessions(run)
    later = await _later_checkpoints(path, run)
    beyond = [row for row in later if _after_backup(run, as_aware_utc(row["at"]))]
    for row in later:
        after = "--backup-end" if row in beyond else "the point"
        print(
            f"  the copy holds a checkpoint of erasure {row['erasure_id']} at "
            f"{as_aware_utc(row['at']).isoformat()}, after {after}"
        )
    if beyond:
        # No copy of that backup holds it: the end is wrong, or so is the copy.
        print(
            f"loom restore-carry: refused: the copy holds checkpoints of {len(beyond)} "
            "carried erasures later than --backup-end, which no copy of that backup holds. "
            "Check --backup-end against the backup's own record, or the store is not that "
            "backup's copy",
            file=sys.stderr,
        )
        return 2
    if later and not checkpoints_after_point:
        # Run again, an erasure would delete what its user wrote after it.
        print(
            f"loom restore-carry: refused: the copy holds checkpoints of {len(later)} "
            "carried erasures later than the point. Check --point against the backup's own "
            "record: when the backup copied the erasure ledger after a saga's later steps, "
            "as a checkpoint at or before the backup's end time and the clocks' skew after it "
            "shows, pass "
            "--checkpoints-after-point",
            file=sys.stderr,
        )
        return 2
    failed = await _steps(path, run)
    if run.unkept:  # before a failed run's end: a run again may find no rows left to say it
        print(
            f"loom restore-carry: {len(run.unkept)} deletes are carried without their "
            "tombstone in the copy's history, which an export of the copy then lacks: keep "
            "this record for another restore of the backup",
            file=sys.stderr,
        )
    if failed:
        print(f"loom restore-carry: {failed} entries failed; run again", file=sys.stderr)
    # Before a failed run's end too: a run again names none of `run.judging`'s.
    unflagged = await _unflagged(run)
    for (org, namespace, *_, name), (version, sources) in sorted(unflagged.items()):
        print(
            f"  summary {org}/{namespace} {name} v{version}: left: it quotes a value a delete "
            "refused, so it is not flagged for review, though its source "
            f"{', '.join(sorted(sources))} was deleted: delete it if its text came from the "
            "deleted value"
        )
    if failed:
        return 1
    uncarried += len(run.not_carried)
    if uncarried:
        print(
            f"loom restore-carry: {uncarried} erasures are not carried: send "
            "`erasure.request` for each one named, after what its line says to do first",
            file=sys.stderr,
        )
    if run.respelled:
        print(
            f"loom restore-carry: {len(run.respelled)} erasures are not carried since the "
            "copy's directory ties their user other spellings than the store's did, or holds "
            "other addresses of theirs verified: put it right and run the apply again before "
            f"any `erasure.request` for one, as its line says ({SPELLINGS_DOC})",
            file=sys.stderr,
        )
    if run.deletes_left:
        print(
            f"loom restore-carry: {len(run.deletes_left)} keys are left that the record does "
            "not prove a delete of: carry each one named whose writer deleted it, as its "
            "line says",
            file=sys.stderr,
        )
    if run.unserved_left:
        print(
            f"loom restore-carry: {len(run.unserved_left)} keys are left that a delete removed "
            "without serving its caller the version: delete each one named again, as its line "
            "says",
            file=sys.stderr,
        )
    summaries = {s: at for s, at in (await _summaries_left(run)).items() if s not in unflagged}
    for (org, namespace, *_, name), (version, sources) in sorted(summaries.items()):
        print(
            f"  summary {org}/{namespace} {name} v{version}: left: written after the store's "
            f"tombstone of its source {', '.join(sorted(sources))}, with no live value there "
            "it could be built from: delete it if its text came from the deleted value"
        )
    summaries |= unflagged
    if summaries:
        print(
            f"loom restore-carry: {len(summaries)} summaries of deleted keys are left: "
            "delete each one named whose text came from the deleted value, as its line says",
            file=sys.stderr,
        )
    if sessions_left:
        print(
            "loom restore-carry: the record may lack session erasures since the point, and "
            "erasures completed since whose request is older than the record's: send "
            "`erasure.request` for each scope erased since then that no line names",
            file=sys.stderr,
        )
    left = (
        uncarried
        or run.respelled
        or sessions_left
        or run.deletes_left
        or run.unserved_left
        or run.unkept
        or summaries
    )
    return UNCARRIED_EXIT if left else 0


# Entries a step reads the copy for at once.
_BATCH = 500  # not a setting: the keys one read of a stopped copy names


async def _steps(path: Path, run: _Apply) -> int:
    """Every step over the record's entries of its kind, a batch at a time; returns the
    entries that failed. Every entry but an erasure is checked against the copy whatever
    its time: a write lands long after it draws its time (a delete waits for its fences, a
    redaction for its mutations), and each such step reads the copy before it writes. An
    erasure that completed before `since` (`_runs_again`) is in the copy, and run again it
    would delete what its user wrote after it. Lines are printed from `since` on, and for
    any earlier entry issued or failed."""
    from server.core.error_summary import error_with_code
    from server.memory.store.rows import identity_key

    since = run.since
    before = earlier = failed = 0
    for step in _STEPS:
        in_time = step.kind == "memory_delete"
        for batch in batched(
            _deletes_in_time(path) if in_time else _numbered(path, step.kind), _BATCH
        ):
            entries = [e for _, e in batch]
            if step.kind in ("memory_delete", UNSERVED):
                run.lines.clear()  # the batch's own
                run.lines.update(((*identity_key(e), int(e["version"])), n) for n, e in batch)
            if step.kind == "erasure":
                kept = [e for e in entries if _runs_again(run.point, e)]
                before, entries = before + len(entries) - len(kept), kept
            try:
                held = await step.read(run, entries) if entries else []
            except Exception as e:  # noqa: BLE001 — a read that fails fails its batch, not the rest
                held, failure = [None] * len(entries), f"failed: {error_with_code(e)}"
            else:
                failure = ""
            for entry, known in zip(entries, held, strict=True):
                status = failure or await _status(step.carry(run, entry, known))
                if status.startswith("failed") and step.failed is not None:
                    step.failed(run, entry)
                if datetime.fromisoformat(entry["at"]) < since and status.startswith("skipped"):
                    earlier += 1
                    continue
                print(f"  {step.kind} {_ids(entry)} at {entry['at']}: {status}")
                failed += status.startswith("failed")
        if step.finish is not None:
            failed += await step.finish(run)
    print(f"  erasures completed before {since.isoformat()}, in the copy: {before}")
    print(f"  earlier entries the copy holds: {earlier}")
    return failed


async def _skipped_erasures_held(path: Path, point: datetime, ch: Any) -> str:
    """Why an erasure the point skips (`_steps`) may not be in the copy, or '': the copy
    holds no completed ledger row of it, which would serve its scope again. One whose
    request the ledger's TTL may have dropped since is left out: a session saga's after
    `SESSION_ROW_LIVE_DAYS`, every other's after `LIVE_LEDGER_DAYS`."""
    from server.core.ch_params import chunks
    from server.erasure.domain.ledger_sql import LIVE_LEDGER_DAYS, SESSION_ROW_LIVE_DAYS

    since, now = _since(point), datetime.now(UTC)

    def kept(e: dict[str, Any]) -> bool:
        days = SESSION_ROW_LIVE_DAYS if e["scope_type"] == "session" else LIVE_LEDGER_DAYS
        return datetime.fromisoformat(e["requested_at"]) > now - timedelta(days=days)

    skipped = sorted(
        str(e["id"]) for e in _read(path, "erasure") if not _runs_again(point, e) and kept(e)
    )
    held: set[str] = set()
    for part in chunks(skipped):
        rows = await ch.query_all(_COMPLETED_IN_COPY, params={"ids": part})
        held.update(str(r["erasure_id"]) for r in rows)
    if missing := [i for i in skipped if i not in held]:
        return (
            f"the copy holds no completed ledger row of erasures that completed before "
            f"{since.isoformat()}: {', '.join(missing)}. Check --point against the "
            "backup's own record: either the backup started before they completed, and "
            "the point is later than its start, or the copy lost their ledger rows"
        )
    return ""


def _uncarried_erasures(path: Path, run: _Apply) -> tuple[int, set[tuple[str, str, str]]]:
    """Name, by the first line of the record that holds its refusals, each user and
    namespace whose erasure refusals the record carries from `run.since` on and no
    carried erasure names: the erasure's request is older than the record's erasures
    (`--past-erasure-window`, or a request just before the window), and its deletes are
    not carried. Then, by its line, each erasure the store completed from `run.since` on
    whose request is older than them (`_late_erasures`) and whose scopes no line named:
    its refusals may be older. Returns how many it named, and the scopes and erasure ids
    named, (org, kind, scope) and (org, "erasure", id); the line holds the scope, never
    printed."""
    from server.erasure.domain.scopes import parse_namespace_list

    named: set[tuple[str, str, str]] = set()
    for e in _read(path, "erasure"):
        if e["scope_type"] == "user_id":
            named.add((str(e["org"]), "user_id", str(e["scope_value"])))
        elif e["scope_type"] == "namespace":
            named.add((str(e["org"]), "namespace", str(e["scope_value"])))
        elif e["scope_type"] == "namespace_list":  # a session's erasure records no refusal
            names = parse_namespace_list(str(e["scope_value"]))
            named.update((str(e["org"]), "namespace", n) for n in names)
    lines: dict[tuple[str, str, str], int] = {}
    for n, e in _numbered(path, "refusal"):
        scope = (str(e["org"]), str(e["scope_kind"]), str(e["scope_value"]))
        if (
            e["scope_kind"] in ("user_id", "namespace")
            # An import's rows hold another deployment's erasure, mapped onto this one.
            and e["source_class"] != "imported"
            and datetime.fromisoformat(e["at"]) >= run.since
            and scope not in named
        ):
            lines.setdefault(scope, n)
    for (org, kind, _), n in sorted(lines.items(), key=lambda item: item[1]):
        print(
            f"  an erasure of the {kind} of {org} at line {n} of {path} is not carried: its "
            "request is older than the record's erasures; send `erasure.request` for it again"
            f"{_ties_first(kind)}"
        )
    shown, count = set(lines), len(lines)
    for n, e in _numbered(path, LATE):
        if datetime.fromisoformat(e["at"]) < run.since:
            continue
        scopes = _refused_scopes(e)
        if not scopes or not scopes <= shown:
            count += 1
            again = (
                _PREVIEW_AGAIN
                if e["scope_type"] == "speaker"
                else f"send `erasure.request` for it again{_ties_first(str(e['scope_type']))}"
            )
            print(
                f"  an erasure of the {e['scope_type']} of {e['org']} completed at line {n} "
                f"of {path} is not carried: its request is older than the record's "
                f"erasures; {again}"
            )
        shown |= scopes | {(str(e["org"]), "erasure", str(e["id"]))}
    return count, shown


def _uncarried_sessions(run: _Apply) -> bool:
    """Whether the point is older than the session erasures the record holds, or than the
    last run of a build that wrote an erasure's receipt best effort (`--past-erasure-window`),
    with the lines that say so: a session's erasure records no refusal, so none erased
    since the point is named, and the receipts of the erasures the record names by them
    (`_late_erasures`) go with the same retention and that build's writes."""
    lines = []
    if run.point < run.sessions_from:
        lines.append(
            f"  the session erasures that deleted before {run.sessions_from.isoformat()} are "
            "carried only where the ledger or a receipt still held them: the store's audit "
            "log, which its retention bounds, may have dropped their receipts, "
            "and the start row of one whose receipt never landed"
        )
        lines.append(
            "  an erasure requested before the record's erasures that completed before then "
            "is named only where a receipt or its ledger row still held it"
        )
    if run.point < run.receipts_from:
        lines.append(
            "  the session erasures an older build ran, to "
            f"{run.receipts_from.isoformat()}, are carried only where the ledger or a "
            "receipt still held them: that build wrote their audit rows best effort"
        )
        lines.append(
            "  an erasure requested before the record's erasures that an older build "
            f"completed, to {run.receipts_from.isoformat()}, is named only where a receipt "
            "or its ledger row still held it: that build wrote its receipt best effort"
        )
    for line in lines:
        print(line)
    return bool(lines)


def _since(point: datetime) -> datetime:
    """The time an erasure is run again from: `margin` and the clocks' skew before the
    point, to the second. Its completion is stamped on its process's clock, which may lag
    the backup's by that skew: one stamped later may have landed while the backup ran, and
    a session's census may be one the copy lacks the deletes of (`_run_in_backup`)."""
    return (point - margin() - clock_skew()).replace(microsecond=0)


def _runs_again(point: datetime, e: dict[str, Any]) -> bool:
    """Whether erasure `e` is run again for `point`: completed from `_since` on."""
    return datetime.fromisoformat(e["at"]) >= _since(point)


def margin() -> timedelta:
    """How long before the point an erasure's completion may be stamped while its ledger
    row lands after it (`saga._record_completed`): five writes of at most the write limit
    each, its governance receipt's insert, its audit receipt's, the rows of the waits it
    ends, then its own row's wait and insert, and three more for the reads between them,
    its count state's and those of the waits. The audit row of each wait it ends is one
    more insert, which this does not count: an erasure that ends many of them while inserts
    run to their limit may land later, and the apply then names it unfinished in the copy
    (`_unfinished_erasures`). Every step of the erasure landed before the stamp."""
    from server.core.ch import write_limit_s

    return timedelta(seconds=8 * write_limit_s())


def clock_skew() -> timedelta:
    """The most a Loom process's clock may differ from the ClickHouse server's that `--point`
    and `--backup-end` are read on (`past_time.CLOCK_MARGIN_S`): the bounds the apply draws
    around them for a time a process stamped allow for it (`_since`, `_trusted_before`,
    `_after_backup`, `_before_backup_end`, `_before_point`)."""
    from server.core.past_time import CLOCK_MARGIN_S

    return timedelta(seconds=CLOCK_MARGIN_S)


async def _unfinished_erasures(path: Path, run: _Apply, named: set[tuple[str, str, str]]) -> int:
    """Name each erasure the copy holds unfinished, however old, that the record does
    not carry: a carried delete in its scope waits for one that will run, as every memory
    write there does. The store holds the rows of each erasure of the record's window,
    and refused the export on any unfinished, abandoned ones included, so this one was
    requested before it. The store may have finished it since, an abandoned one with
    `loom erasure-re-verify --resume`, so the copy may hold rows of its scope that a later
    step deleted, and its refusals older than `run.since` name no line. Returns how many
    it names whose scope or id no line of the record named (`named`,
    `_uncarried_erasures`). The record names one the store completed by its receipt, which
    outlives this row: the copy's ledger drops it with its TTL, 90 days after the request,
    a day after the export at most."""
    from server.erasure.domain.ledger_sql import LIVE_SESSION_ROWS

    carried = {str(e["id"]) for e in _read(path, "erasure")}
    again = 0
    # A session saga's straggler checkpoint can outlive its completed row: a reader takes
    # its rows for 6 days only.
    for row in await run.ch.query_all(f"{_COPY_UNFINISHED} AND {LIVE_SESSION_ROWS}"):
        other_org = run.orgs is not None and str(row["org"]) not in run.orgs
        if other_org or str(row["erasure_id"]) in carried:
            continue
        scopes = _refused_scopes(row) | {(str(row["org"]), "erasure", str(row["erasure_id"]))}
        again += named.isdisjoint(scopes)
        print(
            f"  the copy holds erasure {row['erasure_id']} ({row['org']} "
            f"{row['scope_type']}, {row['status']}), which the record does not carry: "
            f"{_to_finish(row)}"
        )
    return again


async def _later_checkpoints(path: Path, run: _Apply) -> list[dict[str, Any]]:
    """The carried erasures the copy holds a checkpoint of later than the point, each
    with its latest: the point is earlier than the backup's start, the backup ran while
    the saga did, or this store is not a restored copy. One an apply of the record
    completed is left out."""
    from server.core.ch_params import chunks

    carried = sorted({str(e["id"]) for e in _read(path, "erasure")})
    later: list[dict[str, Any]] = []
    for part in chunks(carried):
        params = {"ids": part, "point": to_naive_utc_second(run.point), "actor": run.actor}
        later += await run.ch.query_all(_LATER_CHECKPOINTS, params=params)
    return later


def _refused_scopes(row: dict[str, Any]) -> set[tuple[str, str, str]]:
    """The scopes an erasure records its refusals under, as `_uncarried_erasures` names
    them: a list's under each of its namespaces, and none for a copy's row of a session's
    or a speaker's, which `_COPY_UNFINISHED` reads no value of."""
    from server.erasure.domain.scopes import parse_namespace_list

    org, kind, value = str(row["org"]), str(row["scope_type"]), str(row["scope_value"])
    if kind == "namespace_list":
        return {(org, "namespace", n) for n in parse_namespace_list(value)}
    # A receipt shows a mirror's or a code store's name as `-`, which names no scope.
    return {(org, kind, value)} if value and value != "-" else set()


def _abandoned(row: dict[str, Any]) -> bool:
    """Whether a copy's unfinished erasure was abandoned: it fences no write, and the
    refusal check leaves it out."""
    from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX

    reason = str(row["failure_reason"])
    return row["status"] == "failed" and reason.startswith(ABANDONED_REASON_PREFIX)


# What to send again for a speaker's erasure: its ledger row holds the stored form, which
# `erasure.request` refuses, and its receipt the counts alone.
_PREVIEW_AGAIN = (
    "run `erasure.speaker_preview` for the speaker again, and send `erasure.request` with "
    "the selection it previews and its `preview_sha256`"
)
# Where an operator reads the scope of a copy's erasure the record does not carry: its
# request is older than the live ledger, which `erasure.status` reads.
_SCOPE_OF = "the copy's `loom.erasure_requests` row of the id holds its scope"


def _ties_first(scope: str) -> str:
    """What the line of an erasure the record does not carry adds to its request for a
    user: the record pins none of its spellings that the apply could compare, and the
    request deletes by those the copy's directory ties to the user."""
    if scope != "user_id":
        return ""
    return (
        ", once the copy's directory ties the user the spellings the store's did, since it "
        f"deletes by those ({SPELLINGS_DOC})"
    )


def _to_finish(row: dict[str, Any]) -> str:
    """What an unfinished erasure of the copy that the record does not carry holds up:
    requested before the live ledger, no command runs it again."""
    ties = _ties_first(str(row["scope_type"]))
    if row["scope_type"] == "session":
        return (
            "a session's erasure fences no write and the session's turns are in the copy: "
            f"send `erasure.request` for the session again ({_SCOPE_OF})"
        )
    if row["scope_type"] == "speaker":
        return (
            f"a speaker's erasure fences no write, and no command runs it again: {_PREVIEW_AGAIN}"
        )
    if _abandoned(row):
        return (
            "abandoned, which `loom erasure-re-verify --resume` may have finished in the "
            f"store since: send `erasure.request` for its scope again ({_SCOPE_OF}){ties}"
        )
    return (
        "a carried delete in its scope fails while it runs, and no command runs it again: "
        f"send `erasure.request` for its scope again ({_SCOPE_OF}){ties}, and run the apply "
        "again once the ledger's TTL drops it, 90 days after its request"
    )


@dataclass(frozen=True)
class _Apply:
    """What every step of one apply reads (the copy, whether it writes, the point, and
    the actor of the ledger rows it writes) and what the steps keep across the run."""

    ch: Any
    apply: bool
    point: datetime
    actor: str
    # The record's export time as its header holds it, which the `source_trace` of each
    # tombstone the apply writes names (`_trace`).
    record: str
    # The record's export time, and the time an erasure is run again from (`_since`).
    exported: datetime
    since: datetime
    # When the backup finished (`--backup-end`).
    backup_end: datetime
    # From when the record holds the session erasures the ledger no longer does
    # (`_sessions_from`), and from when no saga runs that may have written its receipt
    # best effort (`_receipts_from`).
    sessions_from: datetime = UNIX_EPOCH
    receipts_from: datetime = UNIX_EPOCH
    # The orgs whose unfinished erasures of the copy it names, None for every org
    # (`apply_record`).
    orgs: frozenset[str] | None = None
    # The versions this run's redaction calls that returned scrubbed, (org, memory id,
    # version): each named one, the copies on its key it returned and the profile
    # versions built from its memory. A mark of the same second is no proof: a call that
    # failed once it marked may share it.
    scrubbed: set[tuple[str, str, int]] = field(default_factory=set)
    # The sweeps a tombstone of which this run wrote or finished, and those a tombstone of
    # which failed: (org, namespace, pattern id).
    sweeps: set[tuple[str, str, str]] = field(default_factory=set)
    failed_sweeps: set[tuple[str, str, str]] = field(default_factory=set)
    # The redactions a dry run would run: (org, memory id, time, the version's hash).
    redactions: set[tuple[str, str, str, str]] = field(default_factory=set)
    # The (org, memory key) pairs whose cached answers and precedents this run deleted (or,
    # in a dry run, would): a later entry of the key finds none, and one of another key
    # none that also names it (`_key_caches`).
    cleared_keys: set[tuple[str, str]] = field(default_factory=set)
    # What this run's redactions took by a key or a text rather than by a version's rows
    # (or, in a dry run, would), by what selects it (`_taken_by`): a later entry's
    # `_absent_version` leaves it.
    taken: set[tuple[str, ...]] = field(default_factory=set)
    # The label columns of each labelled version a redaction entry names and the copy holds,
    # by org, memory id and version, for the audit row that names it (`_redacted`).
    labels: dict[tuple[str, str, int], dict[str, Any]] = field(default_factory=dict)
    # The keys the delete step tombstoned (or, in a dry run, would), and the refusal
    # fingerprints the refusal step wrote (or would): (org, `_FINGERPRINT_KEY`).
    tombstoned: set[tuple[str, ...]] = field(default_factory=set)
    # The keys an entry of which failed in this run's delete step.
    failed_keys: set[tuple[str, ...]] = field(default_factory=set)
    # The delete of each key that removed the newest version (`_newest_deletes`).
    newest: dict[tuple[str, ...], tuple[int, int | None]] = field(default_factory=dict)
    # The version and time of each key's newest memory.delete, which tombstoned the key's
    # version under the other name too (`_whole_deletes`).
    whole: dict[tuple[str, ...], tuple[int, datetime]] = field(default_factory=dict)
    # The version of the newest tombstone of each key a delete wrote with no refusal and no
    # call that names it (`_unserved_deletes`), and the keys it left of those.
    unserved: dict[tuple[str, ...], int] = field(default_factory=dict)
    unserved_left: set[tuple[str, ...]] = field(default_factory=set)
    # The keys whose every memory.delete removed a person's kept version alone
    # (`_kept_keys`), and those of them another live version of which the copy holds, whose
    # run ledger and summaries stay (`_read_apart`).
    kept: frozenset[tuple[str, ...]] = frozenset()
    apart: set[tuple[str, ...]] = field(default_factory=set)
    # And the memory id and type of the row it removed, and its sweep's marker.
    newest_rows: dict[tuple[str, ...], _RemovedRow] = field(default_factory=dict)
    # How the record's deletes of each key retired its chunks, a clear's none
    # (`_chunk_rules`).
    chunk_rules: dict[tuple[str, ...], ChunkRule] = field(default_factory=dict)
    # The time of each key's last delete the record proves, a clear's only when every one
    # is, and the types of the rows its deletes removed, each with the last that removed
    # one of it (`_deletes_of_keys`).
    deleted: dict[tuple[str, ...], tuple[datetime, dict[str, Removed]]] = field(
        default_factory=dict
    )
    # The kinds whose records the record's sweeps of each key retired, each with the last
    # sweep that did (`_swept_of_keys`).
    swept: dict[tuple[str, ...], dict[str, Removed]] = field(default_factory=dict)
    # Each key's versions in the store, of a version a typed record may copy, and the
    # shared copies of each key that hold the scrubbed value there (`_key_carries`).
    histories: dict[tuple[str, ...], list[Version]] = field(default_factory=dict)
    shared: dict[tuple[str, ...], list[tuple[str, int, int]]] = field(default_factory=dict)
    # And the shared copies of each key the store holds unscrubbed, a later promotion's of
    # the text among them, which the apply leaves.
    shared_kept: dict[tuple[str, ...], set[tuple[str, int]]] = field(default_factory=dict)
    # When the record's last redaction of each key ended, as naive UTC (`_asked_through`),
    # and the change request rows the store holds on each key, which a copy keeps.
    asked_through: dict[tuple[str, ...], datetime] = field(default_factory=dict)
    requests_kept: dict[tuple[str, ...], set[HeldRow]] = field(default_factory=dict)
    # The actor each redaction call's row names, by the org and namespace and the mark's
    # time and text: a version a call marked beside the one its row names, a profile's,
    # shares them (`_attribution`).
    actors: dict[tuple[str, ...], str] = field(default_factory=dict)
    fingerprints: set[tuple[str, tuple[str, ...]]] = field(default_factory=set)
    # The erasures this run named not carried, by id (`_erasure`): their removal is the
    # operator's to send again.
    not_carried: set[str] = field(default_factory=set)
    # And those it named not carried since the copy's directory ties their user other
    # spellings than the store's did, or holds other addresses of theirs verified
    # (`_spelling_gaps`): sent again before the directory is put right, one would delete
    # rows the store kept.
    respelled: set[str] = field(default_factory=set)
    # The keys of the delete entries the record does not prove (`_delete_entry`) whose
    # head this run left: whether to delete each is the operator's call. With the line of
    # the record that holds each delete entry of the batch, by key and version, which the
    # line names in place of the key, the record's own.
    deletes_left: set[tuple[str, ...]] = field(default_factory=set)
    lines: dict[tuple[Any, ...], int] = field(default_factory=dict)
    # The keys whose delete this run carried under a later head without keeping its
    # tombstone, which an export of the copy then lacks (`_later_head`).
    unkept: set[tuple[str, ...]] = field(default_factory=set)
    # The summaries nothing tells whether a delete judged (`_Unjudged.after`), each with its
    # version and the keys it was built from, and those an entry of this run judged (or, in
    # a dry run, would), each with the key whose delete did (`_to_judge`).
    doubtful: dict[IdentityKey, tuple[int, frozenset[str]]] = field(default_factory=dict)
    judged: set[tuple[IdentityKey, IdentityKey]] = field(default_factory=set)
    # The keys whose head this run tombstoned, or finished an earlier apply's tombstone of,
    # judging every live summary built from them (`_carried`, `_other_name`).
    judging: set[IdentityKey] = field(default_factory=set)
    # The newest version each of a key's deletes the record proves removed, ascending, with
    # whether a clear's or a sweep's, which removed no type (`_removals_of_keys`).
    removals: dict[tuple[str, ...], list[tuple[int, bool]]] = field(default_factory=dict)
    # Whether the copy's history can hold the tombstone a key's newest delete keeps below
    # a later head, read once a key and head (`_later_head`).
    keepable: dict[tuple[tuple[str, ...], int], bool] = field(default_factory=dict)


async def _status(carry: Awaitable[str]) -> str:
    try:
        return await carry
    except Exception as e:  # noqa: BLE001 — one entry's failure must not stop the rest
        from server.core.error_summary import error_with_code

        return f"failed: {error_with_code(e)}"


def _ids(e: dict[str, Any]) -> str:
    """What names an entry on its line: never a pattern or a scope value."""
    kind = e["kind"]
    if kind == "refusal":
        return f"{e['org']}/{e['namespace']} {e['scope_kind']} ({len(e['fingerprints'])})"
    if kind in ("memory_delete", UNSERVED, "redaction"):
        return f"{e['org']}/{e['namespace']} {e['memory_id']} v{e['version']}"
    if kind == "blacklist":
        return f"{e['pattern_id']} ({e['scope']})"
    if kind == "erasure":
        return f"{e['id']} ({e['org']} {e['scope_type']})"
    return f"{e['org']}/{e['namespace']} {e['subject']}"


async def _audit(
    op: str,
    org: str,
    namespace: str,
    input_obj: Any,
    *,
    strict: bool = False,
    more: dict[str, Any] | None = None,
    row: object = None,
) -> None:
    """The row the op's transport writes, which an in-process call does not, with `more`
    beside its input; `strict` raises when it is not written. Of `row`, the stored memory
    row it names, a labelled one's label too, filed under the row's target, so that only a
    reader the label admits is served it (`audit_label`)."""
    from server.core import audit_label, naming
    from server.memory.app.provenance import writer_actor
    from server.observability import audit

    subject = {**audit.input_subject(input_obj), **(more or {}), "restore_carry": True}
    if row is not None:
        subject |= audit_label.subject_field(row, namespace=namespace)
        namespace = naming.target_of(namespace)
    emit = audit.emit_strict if strict else audit.emit
    await emit(op, org=org, namespace=namespace, actor=writer_actor(), subject=subject)


def _removing(
    run: _Apply, e: dict[str, Any], *, also: str = ""
) -> AbstractAsyncContextManager[Any]:
    """The governed removal path a delete entry's carry writes under, as its op wrote: its
    record, filed under the entry's identity by the writing principal, is written before
    the block's first write, a refused one failing the entry (`governance_journal.removal`).
    A backup from before the removal holds none of it. It names what the carry removes: an
    unserved delete's own memory id, else the record's newest proven delete of the key,
    whose tombstone it writes (`_newest_deletes`): its memory id, under
    memory.delete_version with the version it checked, else under memory.delete, a clear's
    too, whose tables that path's hold, and `also`, the id of the key's version under the
    other name its carry tombstones beside it, as the delete's record named both
    (`handlers._retire_other_names`). Only a proven entry's carry writes. The dry run
    writes nothing, and no record."""
    from server.core import governance_journal
    from server.memory.app.provenance import writer_actor
    from server.memory.store.rows import identity_key

    if not run.apply:
        return nullcontext()
    key = identity_key(e)
    if e["kind"] == UNSERVED:
        memory_id, checked = str(e["memory_id"]), None
    else:
        memory_id, checked = run.newest_rows[key].memory_id, run.newest[key][1]
    body: dict[str, Any] = {"ids": list(dict.fromkeys(i for i in (memory_id, also) if i))}
    path = "memory.delete"
    if checked is not None:
        path, body["version"] = "memory.delete_version", int(checked)
    return governance_journal.removal(
        path,
        org=str(e["org"]),
        namespace=str(e["namespace"]),
        body=body,
        actor=writer_actor(),
        agent=str(e["agent"]),
        user_id=str(e["user_id"]),
        session_id=str(e["session_id"]),
    )


async def _no_read(run: _Apply, entries: list[dict[str, Any]]) -> list[Any]:
    return [None] * len(entries)


async def _heads(run: _Apply, entries: list[dict[str, Any]]) -> list[Any]:
    """The copy's head of each entry's key, tombstoned ones included, and whether an apply
    of the record finished the entry's carry since the head's tombstone
    (`_CARRIED_BY_APPLY`), read for each entry whose head is an earlier apply's tombstone
    of it (`_own_tombstone`), and for the head under the key's other name alike; and, for
    an entry whose carry retires the rows derived from a value the copy holds no live row
    of (`_bound`), the bound when the copy may hold any (`_derived_held`); and, for a key a
    memory.delete removed (`_whole_deletes`), the copy's head of the same identity's key
    under the other name, and when that is none or a tombstone no apply wrote, the delete's
    bound of the rows derived from the version there when the copy may hold any
    (`_paired_bound`, `_other_name`)."""
    import server.memory.store as memory_repo
    from server.core.repo_base import query_all_sliced

    keys = [memory_repo.identity_key(e) for e in entries]
    paired = sorted({_other_name_key(k) for k in keys if k in run.whole})
    by_key = await memory_repo.memory_rows_by_identity_keys(
        [*keys, *paired], ch=run.ch, sequential=True, include_tombstoned=True
    )
    heads = [by_key.get(k) for k in keys]
    others = [by_key.get(_other_name_key(k)) if k in run.whole else None for k in keys]
    finishes = [e for e, h in zip(entries, heads, strict=True) if _own_tombstone(run, e, h)]
    named = zip(entries, others, strict=True)
    finishes += [_under_other_name(e) for e, o in named if _own_tombstone(run, e, o)]
    carried: dict[tuple[str, ...], datetime] = {}
    for org, part in _by_org(finishes):
        asked = sorted({_carry_key(e)[1:] for e in part})
        params = {"org": org, "exported": to_naive_utc(run.exported), "keys": asked}
        for r in await query_all_sliced(run.ch, _CARRIED_BY_APPLY, params, "keys"):
            carried[(org, *(str(r[c]) for c in _CARRIED_KEY))] = as_aware_utc(r["last"])
    await _read_apart(run, entries)
    bounds = [_bound(run, e, h) for e, h in zip(entries, heads, strict=True)]
    bounded = [(e, b) for e, b in zip(entries, bounds, strict=True) if b is not None]
    pairs = [_paired_bound(run, e, o) for e, o in zip(entries, others, strict=True)]
    held, stale, unjudged = await _derived_held(
        run, [*bounded, *(p for p in pairs if p is not None)]
    )
    return [
        _KeyHead(
            h,
            h is not None and _row_since_tombstone(carried.get(_carry_key(e)), h),
            derived=b if _entry_at(e) in held else None,
            summarized=(str(e["org"]), str(e["namespace"]), str(e["memory_key"])) in stale,
            other=o,
            other_derived=p[1] if p is not None and _entry_at(p[0]) in held else None,
            unjudged=unjudged.get(_entry_at(e)),
            other_carried=o is not None
            and _row_since_tombstone(carried.get(_carry_key(_under_other_name(e))), o),
        )
        for e, h, b, o, p in zip(entries, heads, bounds, others, pairs, strict=True)
    ]


async def _read_apart(run: _Apply, entries: list[dict[str, Any]]) -> None:
    """Read into `run.apart` which of the entries' keys that only deletes of a kept version
    removed (`run.kept`) the copy holds another live version of, under either of the
    namespace's two names: the store's delete left the key's run ledger and the summaries
    built from it to that version (`handlers._tombstone_key`), and so does its carry. No
    typed record follows one: no kept version is a kind's row. A version the record also
    proves a delete of retires them in its own carry."""
    from server.core.naming import key_names, target_of
    from server.core.repo_base import query_all_sliced
    from server.memory.store.rows import identity_key

    kept = [e for e in entries if identity_key(e) in run.kept]
    run.apart.difference_update(identity_key(e) for e in kept)
    for org, part in _by_org(kept):
        keys = {identity_key(e) for e in part}
        asked = sorted({(n, k[5]) for k in keys for n in key_names(k[1])})
        params = {"org": org, "keys": asked}
        rows = await query_all_sliced(run.ch, _LIVE_SOURCES, params, "keys")
        live = {identity_key({"org": org, **r}) for r in rows}
        for key in keys:
            named = (target_of(key[1]), key[5])
            if any((target_of(k[1]), k[5]) == named for k in live - {key}):
                run.apart.add(key)


def _under_other_name(e: dict[str, Any]) -> dict[str, Any]:
    """A delete entry as one of its key under the other of its namespace's two names
    (`_other_name_key`), no sweep's: the key its carry tombstones beside its own."""
    from server.memory.store.rows import identity_key

    return {**e, "namespace": _other_name_key(identity_key(e))[1], "swept": ""}


def _types_gone(run: _Apply, key: tuple[str, ...], types: dict[str, Removed]) -> dict[str, Removed]:
    """`types`, those of the rows the deletes of `key` removed, or none while another
    version of the key stays live beside the kept one they removed (`run.apart`): what
    they bound, the key's run ledger, records and live summaries, is that version's."""
    return {} if key in run.apart else types


def _paired_bound(
    run: _Apply, e: dict[str, Any], other: Any
) -> tuple[dict[str, Any], _Bound] | None:
    """For an entry the record proves of a key a memory.delete removed (`_whole_deletes`)
    whose copy holds no row of the same identity's key under the other name, only a
    tombstone no apply wrote, the store's, or a live head at or above the delete's version,
    a later write's: that key as an entry, and the bound of the rows derived from its
    version that the newest such delete retired with it (`handlers._retire_other_names`),
    its search rows below the delete's version and its memory.set chunks by its time, which
    a backup that copied them before the delete and `loom.memory` after holds
    (`_derived_held`); a later head keeps its own (`retire_headless`). Its record and runs
    are the key's, under the target, and the summaries built from it are judged under both
    names: the entry's own carry retires those. None for a live head below the delete's
    version, which `_other_name` tombstones, for an apply's tombstone, which `_other_name`
    finishes when it is this entry's and the other key's own entry carries otherwise, when
    the record's own delete of that key carries them (`_carries_own`), and for a person's
    kept version, which goes with no other (`labels.Pair.others`)."""
    from server.memory.domain.delete_marks import restore_carry_copied
    from server.memory.domain.labels import holds_kept
    from server.memory.store.rows import identity_key

    key = identity_key(e)
    if e.get("unproven") or key not in run.whole:
        return None
    if _carries_own(run, e, _other_name_key(key), other):
        return None
    version, at = run.whole[key]
    if other is not None and restore_carry_copied(other.source_trace) is not None:
        return None
    if other is not None and holds_kept(other):
        return None
    if other is not None and other.tombstoned_at is None and int(other.version) < version:
        return None
    paired = {**e, "namespace": _other_name_key(key)[1], "version": version, "other_name": True}
    return paired, _Bound(version, False, at, {})


def _other_name_key(key: IdentityKey) -> IdentityKey:
    """`key` under the other of its namespace's two names: the target's derived shadow, or
    the shadow's target (`naming.key_names`)."""
    from server.core import naming

    org, namespace, agent, user_id, session_id, memory_key = key
    shadow = naming.is_shadow(namespace)
    other = naming.target_of(namespace) if shadow else naming.shadow_of(namespace)
    return (org, other, agent, user_id, session_id, memory_key)


def _unheaded(run: _Apply, e: dict[str, Any], head: Any) -> bool:
    """Whether the copy holds no live row of the entry's key: no row, or a tombstone no
    apply of the record wrote for the key (`_record_tombstone`), the store's, which a
    backup that copied the derived tables before the delete and loom.memory after holds
    beside the deleted value's rows."""
    if head is None:
        return True
    return head.tombstoned_at is not None and not _record_tombstone(run, e, head)


class _Bound(NamedTuple):
    """What the carry of a delete entry retires of the rows derived from a value the copy
    holds no live row of is bounded by (`retire_headless`): the version of the tombstone
    they go below, whether it is a memory.delete_version's, the time (naive UTC, to the
    second) they were made by, and the types of the rows removed, each with the last delete
    that removed one of it, which bounds a kind's records and a procedure's runs; whether
    only clears and sweeps removed them, which retire the search rows alone
    (`_cleared_only`); and the kinds whose records sweeps retired, each with the last that
    did (`swept`)."""

    version: int
    checked: bool
    before: datetime
    types: dict[str, Removed]
    cleared: bool = False
    whole_by: datetime | None = None
    swept: Mapping[str, Removed] = MappingProxyType({})


def _bound(run: _Apply, e: dict[str, Any], head: Any) -> _Bound | None:
    """`_Bound` of a delete entry, or None when its carry retires none so. With no live
    row of the key (`_unheaded`): the record's deletes of the key (`_newest_deletes`,
    `_deletes_of_keys`). Under a later live head (`_later_head`): the entry's own delete,
    below the head's version, since a write a memory.delete_version did not see is put
    back above its tombstone. An entry the record does not prove has its own, unless a
    proven delete of the key is as late and their carry retires all it would
    (`_covers`): under any head but one older than it that no proven delete removes,
    which it leaves (`_memory_delete`). One of a kept version beside another live version
    of its key bounds the search rows and chunks alone (`_types_gone`)."""
    from server.memory.store.rows import identity_key

    key = identity_key(e)
    removed = _removed_types(e)
    rule = _entry_chunks(e)  # an apply's tombstone's, as its trace names its deletes'
    own = _Bound(
        int(e["version"]),
        rule is not None and rule.checked is not None,
        to_naive_utc(_at(e["at"])),
        _types_gone(run, key, removed),
        not removed,
        None if rule is None else rule.whole_by,
        _swept_types(e),
    )
    later = head is not None and head.tombstoned_at is None and int(head.version) > _removed(e)
    if later:
        below = int(head.version)

        def under(named: Mapping[str, Removed]) -> dict[str, Removed]:
            return {t: d._replace(version=min(d.version, below)) for t, d in named.items()}

        own = own._replace(
            version=min(own.version, below), types=under(own.types), swept=under(own.swept)
        )
    if e.get("unproven"):
        newest = run.newest.get(key)
        if newest is not None and newest[0] >= own.version and _covers(run, key, own):
            return None
        if head is None or head.tombstoned_at is not None or later:
            return own
        proven = newest is not None and _removed(_as_entry(newest)) >= int(head.version)
        return own if proven else None
    if _unheaded(run, e, head):
        rule = _rule(run, key)
        cleared = _cleared_only(run, key)
        version, checked = run.newest[key][0], rule.checked is not None
        swept, (before, removed) = run.swept.get(key, {}), run.deleted[key]
        types = _types_gone(run, key, removed)
        return _Bound(version, checked, before, types, cleared, rule.whole_by, swept)
    return own if later else None


def _covers(run: _Apply, key: tuple[str, ...], own: _Bound) -> bool:
    """Whether the carry of the record's proven deletes of `key` retires every row an
    entry it does not prove, bounded by `own`, would: by a chunk rule and a time no
    narrower, and of each of its types by a delete no earlier. A later delete of another
    type leaves a procedure's runs, or a kind's records, that only the earlier one
    removed, which the entry counts (`_floor`)."""
    before, proven = run.deleted[key]
    if _cleared_only(run, key) or before < own.before:
        return False
    rule = _rule(run, key)
    reach = _reach(rule.checked is not None, rule.whole_by, before)
    own_reach = _reach(own.checked, own.whole_by, own.before)
    if own_reach is not None and (reach is None or reach < own_reach):
        return False  # a memory.delete_version kept the chunks of the key's other heads
    return all(
        t in proven and proven[t].version >= d.version and proven[t].at >= d.at
        for t, d in own.types.items()
    )


def _rule(run: _Apply, key: tuple[str, ...]) -> ChunkRule:
    """How the record's proven deletes of `key` retired its chunks (`_chunk_rules`): as no
    delete when clears alone removed it."""
    from server.memory.domain.delete_marks import ChunkRule

    return run.chunk_rules.get(key) or ChunkRule(None, None)


def _cleared_only(run: _Apply, key: tuple[str, ...]) -> bool:
    """Whether every delete of `key` the record proves is a `memory.clear`'s, which
    tombstoned the row and its search rows alone, or a blacklist sweep's, which retired a
    kind's records beside them (`_swept_of_keys`): none removed a type (`_removed_types`),
    so their carry retires no chunk, run or summary built from the key, nor a record but
    those."""
    return not run.deleted[key][1]


def _as_entry(newest: tuple[int, int | None]) -> dict[str, Any]:
    """A delete the record proves (`_newest_deletes`) as `_removed` reads an entry."""
    return {"version": newest[0], "checked": newest[1]}


def _floor(run: _Apply, key: tuple[str, ...], derived: _Bound) -> _Bound | None:
    """What of the rows an entry the record does not prove counts (`derived`) the carry of
    the record's proven deletes of its `key` also retires: each part of the bound at the
    narrower of the two, its version and time, its chunk rule, a memory.delete_version's
    when either is one, and each of its types at the earlier of its two last deletes, of
    none they did not remove, and a clear's when either is one; else None. Counted at both
    bounds, the rows only its own delete removed are the difference, in the dry run as in
    the apply."""
    from server.memory.domain.delete_marks import Removed

    if key not in run.newest:
        return None
    before, proven = run.deleted[key]
    version, rule = run.newest[key][0], _rule(run, key)
    types = {
        t: Removed(min(d.version, proven[t].version), min(d.at, proven[t].at))
        for t, d in derived.types.items()
        if t in proven
    }
    swept = run.swept.get(key, {})  # a kind's records a proven sweep retires too
    kinds = {
        t: Removed(min(d.version, swept[t].version), min(d.at, swept[t].at))
        for t, d in derived.types.items()
        if t in swept
    }
    reaches = [
        _reach(derived.checked, derived.whole_by, derived.before),
        _reach(rule.checked is not None, rule.whole_by, before),
    ]
    return _Bound(
        min(derived.version, version),
        derived.checked or rule.checked is not None,
        min(derived.before, before),
        types,
        derived.cleared or _cleared_only(run, key),
        min(whole) if len(whole := [r for r in reaches if r is not None]) == 2 else None,
        kinds,
    )


def _reach(checked: bool, whole_by: datetime | None, before: datetime) -> datetime | None:
    """The time by which a bound takes every chunk of its key no served head writes: a
    memory.delete's own (`before`), else that of the newest memory.delete under the
    memory.delete_version (`whole_by`, None for none)."""
    return whole_by if checked else before


def _entry_at(e: dict[str, Any]) -> tuple[Any, ...]:
    """A delete entry by its key and version."""
    from server.memory.store.rows import identity_key

    return (*identity_key(e), int(e["version"]))


class _Unjudged(NamedTuple):
    """The live summaries of a restored copy built from a key a delete the record proves
    removed, which that delete may not have judged there: a backup that copied loom.memory
    after the delete's tombstone and before its judgement holds them, serving the deleted
    text (`handlers._retire_other_names`). Those written before the delete (`before`) the
    carry judges as the delete did. One written after it while the copy holds no live row
    the summary could be built from (`after`) may be a copy of an older one, a lock's or a
    touch's, that the delete judged, or one written since from a value read before it,
    which the store kept: nothing tells, so it is named, with its version here, when the
    run ends and no entry has judged or removed it (`_summaries_left`)."""

    before: frozenset[IdentityKey] = frozenset()
    after: Mapping[IdentityKey, int] = MappingProxyType({})


class _KeyHead(NamedTuple):
    """The copy's head of a delete entry's key (`_heads`): whether an apply finished the
    entry's carry since the head's tombstone; for a value the copy holds no live row of,
    the bound of its rows the copy may hold (`_bound`), else None; whether the copy
    holds a tombstoned summary built from the key with a live search row; and, for a key a
    memory.delete removed, the copy's head of the key under the other name, tombstoned
    ones included, or None, and the bound of the rows derived from the version there the
    copy may hold when it holds no live row of it (`_paired_bound`, `_other_name`). And
    the live summaries built from the key that the delete left to judge (`_unjudged`), and
    whether an apply finished that other head's carry since its tombstone."""

    head: Any
    carried: bool = False
    derived: _Bound | None = None
    summarized: bool = False
    other: Any = None
    other_derived: _Bound | None = None
    unjudged: _Unjudged | None = None
    other_carried: bool = False


async def _derived_held(
    run: _Apply, bounded: list[tuple[dict[str, Any], _Bound]]
) -> tuple[set[tuple[Any, ...]], set[tuple[str, str, str]], dict[tuple[Any, ...], _Unjudged]]:
    """Of the entries of `bounded`, by `_entry_at`, those whose key the copy may hold rows
    derived from within each one's bound (`_headless`, `_later_head`): a live search row
    below its version, a live memory.set chunk of its user or of none made by its time, an
    active typed record of its writer below the version of the last delete or sweep of its
    kind, a procedure's run by the time of the last delete of a procedure, the last two
    the key's under its target and read only for a kind's key or a procedure's, by the
    types of the rows its deletes removed and the kinds its sweeps retired the records of,
    a live search row of a summary built from the key that the copy holds tombstoned, or a
    live summary its delete left to judge; the (org, namespace, key) of those last but one
    (`_stale_summaries`); and by entry those last (`_unjudged`). `retire_headless` reads
    each again but these, by the key's types."""
    from server.core.naming import target_of
    from server.core.repo_base import query_all_sliced
    from server.memory.domain.memory_types import KIND_TYPES
    from server.memory.domain.set_chunk_session import set_chunk_session_id
    from server.memory.store.rows import identity_key

    held: set[tuple[Any, ...]] = set()
    stale: set[tuple[str, str, str]] = set()
    unjudged: dict[tuple[Any, ...], _Unjudged] = {}
    by_org: dict[str, list[tuple[dict[str, Any], _Bound]]] = {}
    for e, b in bounded:
        by_org.setdefault(str(e["org"]), []).append((e, b))
    for org, part in by_org.items():
        keys = sorted({identity_key(e)[1:] for e, _ in part})
        lowest: dict[tuple[str, ...], int] = {}
        params = {"org": org, "keys": keys}
        for r in await query_all_sliced(run.ch, _HEADLESS_VECTORS, params, "keys"):
            lowest[(org, *(str(r[c]) for c in _HEADLESS_KEY))] = int(r["lowest"])
        sessions = sorted({(k[0], set_chunk_session_id(k[4]), k[4]) for k in keys})
        params = {"org": org, "keys": sessions}
        chunked = {
            (str(r["namespace"]), str(r["memory_key"]), str(r["user_id"])): to_naive_utc(
                _at(r["first"])
            )
            for r in await query_all_sliced(run.ch, _HEADLESS_CHUNKS, params, "keys")
        }
        kinds = [e for e, b in part if (b.types.keys() | b.swept.keys()) & KIND_TYPES]
        recorded: dict[tuple[str, ...], int] = {}
        if kinds:
            # A kind's record and a procedure's runs are the key's, under its target.
            named = sorted({(target_of(str(e["namespace"])), str(e["memory_key"])) for e in kinds})
            params = {"org": org, "keys": named}
            for r in await query_all_sliced(run.ch, _HEADLESS_RECORDS, params, "keys"):
                recorded[(org, *(str(r[c]) for c in _HEADLESS_KEY))] = int(r["lowest"])
        procedures = [e for e, b in part if "procedural" in b.types]
        ran: dict[tuple[str, str], datetime] = {}
        if procedures:
            named = sorted(
                {(target_of(str(e["namespace"])), str(e["memory_key"])) for e in procedures}
            )
            params = {"org": org, "keys": named}
            for r in await query_all_sliced(run.ch, _HEADLESS_RUNS, params, "keys"):
                ran[(str(r["namespace"]), str(r["memory_key"]))] = to_naive_utc(_at(r["first"]))
        built = await _summaries(run, org, {(k[0], k[4]) for k in keys})
        summarized = await _stale_summaries(run, built, {(k[0], k[4]) for k in keys})
        stale |= {(org, *source) for source in summarized}
        left = await _unjudged(run, org, built, part)
        unjudged |= left
        for e, b in part:
            key = identity_key(e)
            ns, user, memory_key = key[1], key[3], key[5]
            below = key in lowest and lowest[key] < b.version
            made = (chunked.get((ns, memory_key, u)) for u in ("-", user or "-"))
            chunks = not b.cleared and any(
                first is not None and first <= b.before for first in made
            )
            of_target = (key[0], target_of(ns), *key[2:])
            records = any(
                recorded.get(of_target, d.version) < d.version
                for t, d in (*b.types.items(), *b.swept.items())
                if t in KIND_TYPES
            )
            first, ran_by = ran.get((target_of(ns), memory_key)), b.types.get("procedural")
            runs = ran_by is not None and first is not None and first <= ran_by.at
            # A paired bound's summaries are the entry's own (`_paired_bound`).
            judged = not e.get("other_name") and (ns, memory_key) in summarized
            open_ = _entry_at(e) in left and bool(left[_entry_at(e)].before)
            if below or chunks or records or runs or judged or open_:
                held.add(_entry_at(e))
    return held, stale, unjudged


class _Summary(NamedTuple):
    """A summary the copy holds, by the source it names (`_summaries`): its key and version,
    that source, a key under its target, whether it is tombstoned, whether it is redacted,
    and whether it is `conflicted` since a delete of a source of it, this one or another."""

    key: IdentityKey
    version: int
    source: tuple[str, str]
    gone: bool
    redacted: bool
    flagged: bool


async def _summaries(run: _Apply, org: str, sources: set[tuple[str, str]]) -> list[_Summary]:
    """The copy's summaries built from `sources`, (namespace, memory key) pairs, each once a
    source it names. A summary is read under the source's target and the target's derived
    shadow, as a delete of the source judges it under both (`consolidated_dependents_of`)."""
    from server.core.naming import key_names, target_of
    from server.core.repo_base import query_all_sliced
    from server.memory.store.rows import identity_key

    if not sources:
        return []
    asked = sorted({(n, f"src:{key}") for ns, key in sources for n in key_names(ns)})
    params = {"org": org, "namespaces": sorted({n for n, _ in asked}), "keys": asked}
    return [
        _Summary(
            identity_key({"org": org, **r}),
            int(r["version"]),
            (target_of(str(r["namespace"])), str(r["source"]).removeprefix("src:")),
            bool(r["gone"]),
            bool(r["redacted"]),
            bool(r["flagged"]),
        )
        for r in await query_all_sliced(run.ch, _SUMMARIES, params, "keys")
    ]


async def _unjudged(
    run: _Apply,
    org: str,
    built: list[_Summary],
    part: list[tuple[dict[str, Any], _Bound]],
) -> dict[tuple[Any, ...], _Unjudged]:
    """`_Unjudged` of each entry of `part` whose newest delete but a clear or a sweep, which
    judge no summary, may have landed as the backup ran (`_since`): an older one judged its
    summaries before the backup, and what it left the store serves too. An entry the record
    does not prove a delete of leaves them. A flag on a summary written before the delete is
    an earlier one's. On one written since it may be either's: the delete flagged each
    summary it kept, so one it would have deleted (`deleted_with_source`) may be a copy of
    one it did."""
    import server.memory.store as memory_repo
    from server.core.naming import key_names, target_of
    from server.core.repo_base import query_all_sliced
    from server.memory.store.rows import identity_key

    live = [s for s in built if not s.gone]
    if not live:
        return {}
    found: dict[tuple[Any, ...], tuple[IdentityKey, int, list[_Summary]]] = {}
    for e, b in part:
        if e.get("unproven") or e.get("other_name") or not b.types:
            continue
        key, last = identity_key(e), max(b.types.values())
        named = [s for s in live if s.source == (target_of(key[1]), key[5])]
        if named and as_aware_utc(last.at) >= run.since:
            found[_entry_at(e)] = (key, last.version, named)
    asked = {
        (n, key[5])
        for key, version, named in found.values()
        for n in key_names(key[1])
        if any(s.version >= version for s in named)
    }
    params = {"org": org, "keys": sorted(asked)}
    rows = await query_all_sliced(run.ch, _LIVE_SOURCES, params, "keys") if asked else []
    held = [(identity_key({"org": org, **r}), int(r["version"])) for r in rows]

    def sourced(s: _Summary) -> bool:
        """Whether the copy holds a live row it may be built from: of these entries' keys,
        only one the delete did not remove (`_bound`), or the key's under its other name,
        which the delete kept or whose own tombstone the apply carries with it
        (`_other_name`), judging the summary."""
        return any((target_of(k[1]), k[5]) == s.source and v < s.version for k, v in held)

    unjudged: dict[tuple[Any, ...], _Unjudged] = {}
    for at, (key, version, named) in found.items():
        later = [s for s in named if s.version >= version and not s.redacted]
        since = [s for s in later if not sourced(s)]
        flagged = {s.key: s.version for s in since if s.flagged}
        doubtful = await memory_repo.deleted_with_source(key, version, flagged, ch=run.ch)
        unjudged[at] = _Unjudged(
            frozenset(s.key for s in named if s.version < version),
            {s.key: s.version for s in since if not s.flagged or s.key in doubtful},
        )
    return unjudged


async def _stale_summaries(
    run: _Apply, built: list[_Summary], sources: set[tuple[str, str]]
) -> set[tuple[str, str]]:
    """Of `sources`, (namespace, memory key) pairs, those a summary built from which
    (`built`) the copy holds tombstoned, its search row live below its tombstone: a backup
    that copied the search rows before a delete of the source and loom.memory after holds
    it, which `retire_tombstoned_dependents` retires."""
    import server.memory.store as memory_repo
    from server.core.naming import target_of
    from server.memory.store.rows import IDENTITY_COLUMNS, identity_key

    tombstones: dict[IdentityKey, int] = {}
    cites: dict[IdentityKey, set[tuple[str, str]]] = {}
    for s in built:
        if s.gone:
            tombstones[s.key] = s.version
            cites.setdefault(s.key, set()).add(s.source)
    if not tombstones:
        return set()
    live = await memory_repo.live_rows_for_keys(
        list(tombstones), ch=run.ch, sequential=True, columns=(*IDENTITY_COLUMNS, "version")
    )
    stale = {identity_key(r) for r in live if int(r["version"]) < tombstones[identity_key(r)]}
    cited = set().union(*(cites[s] for s in stale))
    return {(ns, key) for ns, key in sources if (target_of(ns), key) in cited}


def _row_since_tombstone(last: datetime | None, head: Any) -> bool:
    """Whether the row an apply last wrote for a carry, at `last`, came after `head`'s
    tombstone, stamped to the second."""
    tombstoned = as_aware_utc(head.tombstoned_at) if head.tombstoned_at is not None else None
    return last is not None and tombstoned is not None and last >= tombstoned


def _sweep(e: dict[str, Any]) -> tuple[str, str, str] | None:
    """The (org, namespace, pattern id) of a sweep's tombstone, or None for a delete's. The
    op names the target and sweeps its derived shadow too: a tombstone under either name
    is the target's sweep's."""
    from server.core.naming import target_of
    from server.memory.domain.expire_reasons import SWEEP_REASON_PREFIX

    if not (swept := str(e["swept"])):
        return None
    namespace = target_of(str(e["namespace"]))
    return (str(e["org"]), namespace, swept.removeprefix(SWEEP_REASON_PREFIX))


def _removed_types(e: dict[str, Any]) -> dict[str, Removed]:
    """The types of the rows a delete entry removed, each with the last delete that removed
    one of it: its tombstone's, at its own version and time, or those an apply's tombstone
    names, which keeps the type of the copy's head, a row no delete of the store removed
    (`_delete_entry`). None for a clear's, which removed the row and its search rows
    alone, nor for a sweep's, which removed those and a kind's records alone
    (`_swept_types`), nor for an apply's tombstone of a key only clears and sweeps
    removed."""
    from server.memory.domain.delete_marks import Removed

    if "removed_types" in e:
        return {str(t): Removed(int(v), _naive(at)) for t, v, at in e["removed_types"]}
    if e.get("swept"):
        return {}
    return {str(e["memory_type"]): Removed(int(e["version"]), _naive(e["at"]))}


def _swept_types(e: dict[str, Any]) -> dict[str, Removed]:
    """The kinds whose records a delete entry's sweeps retired, each with the last sweep
    that did: a sweep's tombstone's own kind, at its version and time, as a sweep
    retires its rows' records (`tombstone_cascade_by_ids`), or those an apply's tombstone
    names (`_delete_entry`); none for a delete's or a clear's."""
    from server.memory.domain.delete_marks import Removed
    from server.memory.domain.memory_types import KIND_TYPES

    if "swept_types" in e:
        return {str(t): Removed(int(v), _naive(at)) for t, v, at in e["swept_types"]}
    if not e.get("swept") or "removed_types" in e or str(e["memory_type"]) not in KIND_TYPES:
        return {}
    return {str(e["memory_type"]): Removed(int(e["version"]), _naive(e["at"]))}


def _removed(e: dict[str, Any]) -> int:
    """The newest version a delete entry removed: the one a memory.delete_version
    checked, else every version before its own."""
    return int(e["version"]) - 1 if e["checked"] is None else int(e["checked"])


class _RemovedRow(NamedTuple):
    """The row a delete removed, as its entry holds it: its memory id and type, the marker
    of the sweep that removed it ('' for a delete's), who wrote it and the class of what it
    was written from (`_WRITER_COLUMNS`), and what its label columns hold (`_label`)."""

    memory_id: str
    memory_type: str
    swept: str
    actor: str
    source_class: str
    label: dict[str, Any]


def _newest_deletes(
    path: Path,
) -> tuple[dict[tuple[str, ...], tuple[int, int | None]], dict[tuple[str, ...], _RemovedRow]]:
    """The version, and the version checked, of the record's delete of each key that
    removed the newest version: the one tombstone the apply writes for the key stands for
    that delete (`_trace`), which removed every version through it. And the row it removed,
    which the tombstone the apply writes for it in a copy that holds no row of the key
    keeps (`_keep_delete`)."""
    from server.memory.store.rows import identity_key

    newest: dict[tuple[str, ...], dict[str, Any]] = {}
    for e in _read(path, "memory_delete"):
        if e.get("unproven"):  # the apply writes no tombstone for it
            continue
        held = newest.get(key := identity_key(e))
        if held is None or (_removed(e), int(e["version"])) > (
            _removed(held),
            int(held["version"]),
        ):
            newest[key] = e
    versions = {k: (int(e["version"]), e["checked"]) for k, e in newest.items()}
    rows = {
        k: _RemovedRow(
            str(e["memory_id"]),
            str(e["memory_type"]),
            str(e["swept"]),
            str(e["actor"]),
            str(e["source_class"]),
            e.get("label") or {},
        )
        for k, e in newest.items()
    }
    return versions, rows


def _chunk_rules(path: Path) -> dict[tuple[str, ...], ChunkRule]:
    """How the record's proven deletes of each key retired its memory.set chunks
    (`ChunkRule`): the version the newest of them that retired any checked, ordered as
    `_newest_deletes` orders them, and the time of the newest memory.delete, by which every
    chunk of the key went. A clear retired none: a key only clears removed has no rule. An
    apply's tombstone names the rule of the deletes it carried (`_entry_chunks`)."""
    from server.memory.domain.delete_marks import ChunkRule
    from server.memory.store.rows import identity_key

    newest: dict[tuple[str, ...], tuple[tuple[int, int], int | None]] = {}
    whole: dict[tuple[str, ...], datetime] = {}
    for e in _read(path, "memory_delete"):
        if e.get("unproven") or (rule := _entry_chunks(e)) is None:
            continue
        key, order = identity_key(e), (_removed(e), int(e["version"]))
        if key not in newest or order > newest[key][0]:
            newest[key] = (order, rule.checked)
        if rule.whole_by is not None:
            whole[key] = max(whole.get(key, rule.whole_by), rule.whole_by)
    return {key: ChunkRule(checked, whole.get(key)) for key, (_, checked) in newest.items()}


def _entry_chunks(e: dict[str, Any]) -> ChunkRule | None:
    """How a delete entry retired its key's chunks: a memory.delete_version only its own
    value's, by the version it checked, a memory.delete every chunk of the key by its
    time, a clear none (None); an apply's tombstone as its trace names its deletes'
    (`chunks`), or, of none, as its own delete."""
    from server.memory.domain.delete_marks import ChunkRule

    if "chunks" in e:
        checked, whole_by = e["chunks"]
        return ChunkRule(checked, None if whole_by is None else _naive(whole_by))
    if not _removed_types(e):
        return None
    if e["checked"] is not None:
        return ChunkRule(int(e["checked"]), None)
    return ChunkRule(None, to_naive_utc(_at(e["at"])))


def _deletes_of_keys(path: Path) -> dict[tuple[str, ...], tuple[datetime, dict[str, Removed]]]:
    """The time of the record's last delete of each key it proves, as naive UTC, a clear's
    or a sweep's only when every one of them is one (neither retired a chunk), and the
    types of the rows
    its deletes removed, each with the last of them that removed one of it: what a delete
    of a key the copy holds no live row of retires is bounded by them (`_bound`), the
    chunks a carried delete retires of a value the copy lacks by the time
    (`_carried`), and a type's records and runs by its own last delete: another writer's
    procedure may record a run at the key after a delete of one and before a later delete
    of another type, which left it."""
    from server.memory.store.rows import identity_key

    deleted: dict[tuple[str, ...], tuple[datetime, dict[str, Removed]]] = {}
    for e in _read(path, "memory_delete"):
        if e.get("unproven"):
            continue
        at, kinds = to_naive_utc(_at(e["at"])), _removed_types(e)
        if (held := deleted.get(key := identity_key(e))) is not None:
            # A clear removed no type, and its time bounds no chunk (`_cleared_only`): it
            # is the key's time only when every delete of the key is one.
            if bool(kinds) == bool(held[1]):
                at = max(at, held[0])
            elif not kinds:
                at = held[0]
            kinds = {t: _later(kinds.get(t), held[1].get(t)) for t in kinds.keys() | held[1]}
        deleted[key] = (at, kinds)
    return deleted


def _swept_of_keys(path: Path) -> dict[tuple[str, ...], dict[str, Removed]]:
    """The kinds whose records the record's sweeps of each key retired, each with the last
    of them that did (`_swept_types`): a sweep retires nothing else derived from its row,
    so in every other bound of the key's carry it counts as a clear."""
    from server.memory.store.rows import identity_key

    swept: dict[tuple[str, ...], dict[str, Removed]] = {}
    for e in _read(path, "memory_delete"):
        if e.get("unproven") or not (kinds := _swept_types(e)):
            continue
        held = swept.setdefault(identity_key(e), {})
        for t, d in kinds.items():
            held[t] = _later(d, held.get(t))
    return swept


def _removals_of_keys(path: Path) -> dict[tuple[str, ...], list[tuple[int, bool]]]:
    """The newest version each delete of each key the record proves removed (`_removed`),
    ascending, with whether a clear's or a sweep's, which names no type it removed
    (`_removed_types`): the first that removed a copy's head is its removal
    (`_head_cleared`). An entry of an apply's tombstone whose trace names a clear or a
    sweep as the first removal of the head it was written over (`head_cleared`) adds that
    one, first among those of its version."""
    from server.memory.store.rows import identity_key

    removals: dict[tuple[str, ...], list[tuple[int, bool]]] = {}
    for e in _read(path, "memory_delete"):
        if e.get("unproven"):
            continue
        held = removals.setdefault(identity_key(e), [])
        types = _removed_types(e)
        if "removed_types" in e and types:
            # An apply's tombstone stands for the key's deletes, the newest a clear's maybe:
            # the last delete of a type it names removed what came before its version.
            held.append((max(d.version for d in types.values()) - 1, False))
        else:
            held.append((_removed(e), not types))
        if e.get("head_cleared"):
            held.append((int(e["head_cleared"]), True))
    return {key: sorted(v, key=lambda r: (r[0], not r[1])) for key, v in removals.items()}


def _head_cleared(run: _Apply, key: tuple[str, ...], copied: int) -> bool:
    """Whether the first of the record's proven deletes of `key` that removed the copy's
    head at version `copied` is a clear's or a sweep's, which left the summaries built from
    it and its own type's records, but the kind's a sweep retired (`_removals_of_keys`,
    `_swept_of_keys`)."""
    return next((clear for removed, clear in run.removals.get(key, []) if removed >= copied), False)


def _later(a: Removed | None, b: Removed | None) -> Removed:
    """The later of two deletes of a type, by version and by time."""
    from server.memory.domain.delete_marks import Removed

    held = [d for d in (a, b) if d is not None]
    return Removed(max(d.version for d in held), max(d.at for d in held))


def _key_carries(path: Path) -> dict[str, Any]:
    """What a key's first redaction entries in the record carry for every entry of the key
    (`_redaction_entries`): the shared copies of it that hold the scrubbed value in the
    store (`shared`), by the key, and its versions there (`histories`), the change request
    rows the store holds on it (`requests_kept`) and when its last redaction ended
    (`asked_through`), by the key under its namespace's target (`_home_key`), as `_Apply`
    holds them."""
    from server.memory.domain.redaction_lineage import Version

    histories: dict[tuple[str, ...], list[Version]] = {}
    shared: dict[tuple[str, ...], list[tuple[str, int, int]]] = {}
    asked: dict[tuple[str, ...], datetime] = {}
    kept: dict[tuple[str, ...], set[HeldRow]] = {}
    shared_kept: dict[tuple[str, ...], set[tuple[str, int]]] = {}
    actors: dict[tuple[str, ...], str] = {}
    for e in _read(path, "redaction"):
        key, both = _entry_key(e), _home_key(e)
        if "key_history" in e:
            histories[both] = [
                Version(int(v), str(sha), tombstoned=bool(tomb), redacted=bool(red))
                for v, sha, tomb, red in e["key_history"]
            ]
        if "shared" in e:
            shared[key] = [(str(k), int(v), int(after)) for k, v, after in e["shared"]]
        if "shared_kept" in e:
            shared_kept[key] = {(str(k), int(v)) for k, v in e["shared_kept"]}
        rows = e.get("requests_kept") or []
        kept.setdefault(both, set()).update((str(m), str(f), str(r), str(t)) for m, f, r, t in rows)
        if "redacted_by" in e:
            mark, by = (str(e["at"]), str(e["redaction_reason"])), str(e["redacted_by"])
            # Two calls' actors on one mark: nothing tells which marked the profile's.
            actors[(*key[:2], *mark)] = by if actors.get((*key[:2], *mark), by) == by else ""
        ended = _naive(e.get("asked_through") or e["ended_at"] or e["at"])
        asked[both] = max(asked.get(both, ended), ended)
    return {
        "histories": histories,
        "shared": shared,
        "shared_kept": shared_kept,
        "asked_through": asked,
        "requests_kept": kept,
        "actors": actors,
    }


def _asked_through(run: _Apply, e: dict[str, Any]) -> datetime:
    """The change requests on the entry's key the store's redactions of it deleted
    (`change_requests.purge_keys`) were asked by the end of the record's last redaction of
    the key, within `_asked_margin`. One asked since the store keeps, and so does the copy,
    as one asked within that bound that the record names the store holding
    (`_asked_kept`)."""
    return run.asked_through[_home_key(e)] + _asked_margin()


def _home_key(e: dict[str, Any]) -> IdentityKey:
    """The entry's key under its namespace's target, where the key's typed records are
    stored; a redaction of a version stored under either name of the key deletes the
    change requests filed under both."""
    from server.core import naming

    org, namespace, agent, user_id, session_id, memory_key = _entry_key(e)
    return (org, naming.target_of(namespace), agent, user_id, session_id, memory_key)


def _asked_kept(run: _Apply, e: dict[str, Any]) -> KeptAsks:
    """The change request rows the store holds on each redacted key of the entry's
    namespace, by the key in it, which its redactions left (`_held_requests`): a redaction
    deletes the requests on the profile keys built from the memory too, which the record
    names on their own entries, and a purge leaves those of the keys it covers. A copy's row
    of one is kept when asked after the end of the record's last redaction of the entry's
    key, less the clocks' bound: an ask replaced the row of the same change and requester,
    and one asked before that end and the bound the store's redaction deleted."""
    from server.memory.store.change_requests import KeptAsks

    where = _home_key(e)
    rows = {
        (key[2], key[3], key[4], key[5]): kept
        for key, kept in run.requests_kept.items()
        if key[:2] == where[:2]
    }
    return KeptAsks(rows, run.asked_through[where] - _asked_margin())


def _promoted_by(e: dict[str, Any]) -> int:
    """The last version stamp (`next_version`'s epoch ns) a shared copy promoted by the
    entry's redaction carries, within the clocks' bound (`clock_skew`): a copy of its text
    promoted past it that the record does not name is a later promotion, which the store's
    redaction left (`_scrub_shared_copies`)."""
    return _second_end_ns(_at(e["at"]) + clock_skew())


def _asked_margin() -> timedelta:
    """The ledger's bound on the clocks' skew, and a second: the record dates a redaction
    to the second."""
    from server.erasure.app.ledger_reads import LEDGER_CLOCK_MARGIN_S

    return timedelta(seconds=LEDGER_CLOCK_MARGIN_S + 1)


def _take_requests(run: _Apply, e: dict[str, Any]) -> bool:
    """Take the change requests on the entry's key, and say whether they were still free:
    the first entry of the key, under either of its names, takes them all
    (`_asked_through` bounds them by the key's last redaction), in the dry run as in the
    apply."""
    taken = ("requests", *_home_key(e))
    left = taken not in run.taken
    run.taken.add(taken)
    return left


def _trace(run: _Apply, e: dict[str, Any], copied: int) -> str:
    """The `source_trace` of the tombstone the apply writes for the entry over the copy's
    head at version `copied` (0 for none): the record's, the delete of its key the record
    holds that removed the newest version, which a later export reads (`_entries`), the
    types of the rows its deletes of the key removed, each with the last that removed one
    of it, and the kinds whose records its sweeps of the key retired, each with the last
    that did, which bound what the carry retires and which that export names the delete by
    (`_delete_entry`), and that head, whose text the tombstone holds, which a redaction of
    it scrubs (`redaction._carried_over`), with whether a clear or a sweep removed it first
    (`_head_cleared`), which that export carries too. A later delete of the key is skipped
    once the first is carried, so its version would be lost."""
    from server.memory.domain.delete_marks import restore_carry_trace
    from server.memory.store.rows import identity_key

    key = identity_key(e)
    cleared = bool(copied) and _head_cleared(run, key, copied)
    return restore_carry_trace(
        run.record,
        *run.newest[key],
        copied,
        run.deleted[key][1],
        head_cleared=cleared,
        chunks=run.chunk_rules.get(key),
        swept=run.swept.get(key),
    )


def _own_tombstone(run: _Apply, e: dict[str, Any], head: Any) -> bool:
    """Whether `head` is a tombstone an earlier apply of the record wrote for the entry:
    its trace (`_record_tombstone`), with the entry's sweep marker or, for a delete's,
    none. A key the record holds a sweep and a delete of is tombstoned by one of them. The
    apply writes none for an entry the record does not prove (`_memory_delete`)."""
    from server.memory.domain.expire_reasons import SWEEP_REASON_PREFIX

    if e.get("unproven") or not _record_tombstone(run, e, head):
        return False
    reason = str(head.expire_reason or "")
    return (reason if reason.startswith(SWEEP_REASON_PREFIX) else "") == str(e["swept"])


def _record_tombstone(run: _Apply, e: dict[str, Any], head: Any) -> bool:
    """Whether `head` is a tombstone an earlier apply of the record wrote for the entry's
    key, for this entry or for the key's other entry, a sweep's or a delete's: its trace
    (`_trace`). The entry it is not its own of leaves it to that one, which finishes it."""
    from server.memory.domain.delete_marks import restore_carry_copied
    from server.memory.store.rows import identity_key

    if head is None or head.tombstoned_at is None or identity_key(e) not in run.newest:
        return False
    copied = restore_carry_copied(head.source_trace)
    return copied is not None and head.source_trace == _trace(run, e, copied)


def _carry_key(e: dict[str, Any]) -> tuple[str, ...]:
    """The org and `_CARRIED_KEY` of the audit row that says the entry's carry finished:
    its sweep's, or its key's delete."""
    if (sweep := _sweep(e)) is not None:
        org, namespace, pattern_id = sweep
        return (org, "blacklist.sweep", namespace, "", "", "", "", pattern_id)
    who = (str(e[c]) for c in ("org", "namespace", "agent", "user_id", "session_id"))
    org, namespace, agent, user_id, session_id = who
    return (org, "memory.delete", namespace, agent, user_id, session_id, str(e["memory_key"]), "")


async def _memory_delete(run: _Apply, e: dict[str, Any], held: _KeyHead) -> str:
    """The carry of a delete entry (`_key_delete`), after, for a key a memory.delete
    removed, that of the key's version under the other name (`_other_name`). It keeps the
    summaries built from the key that nothing tells whether the delete judged for the run's
    end (`_Unjudged`)."""
    from server.memory.store.rows import identity_key

    key = identity_key(e)
    if key in run.failed_keys:  # its head may have moved since the batch's read
        return "failed: an earlier entry of the key failed; run again"
    paired = await _other_name(run, e, held)
    status = await _key_delete(run, e, held)
    if status.startswith("failed"):
        return status
    if paired and status.startswith(("skipped", "not carried")):
        status = f"{ISSUED if run.apply else WOULD}, only {paired}; {status}"
    elif paired:
        status = f"{status}, and {paired}"
    for summary, version in (held.unjudged.after if held.unjudged is not None else {}).items():
        _, sources = run.doubtful.get(summary, (version, frozenset()))
        run.doubtful[summary] = (version, sources | {key[5]})
    return status


def _whole_deletes(path: Path) -> dict[tuple[str, ...], tuple[int, datetime]]:
    """The version and time (naive UTC) of the record's newest memory.delete of each key it
    proves, by that delete's own tombstone: the op tombstones the key's version under the
    other name of its namespace's two with the one it is served
    (`handlers._retire_other_names`), unannounced and with no refusal: an entry of its own
    kind (`_UNSERVED_DELETES`), carried with this one (`_other_name`).
    A memory.delete_version, a clear, a sweep and a memory.delete of a kept version
    (`_removes_kept`) tombstone their own row alone. An apply's
    tombstone stands for none: the one an earlier apply wrote under the other name is an
    entry of that key of its own."""
    from server.memory.store.rows import identity_key

    whole: dict[tuple[str, ...], tuple[int, datetime]] = {}
    for e in _read(path, "memory_delete"):
        if e.get("unproven") or e["swept"] or e["checked"] is not None or "removed_types" in e:
            continue
        if _removes_kept(e):
            continue
        key, made = identity_key(e), (int(e["version"]), to_naive_utc(_at(e["at"])))
        whole[key] = max(whole.get(key, made), made)
    return whole


def _unserved_deletes(path: Path) -> dict[tuple[str, ...], int]:
    """The version of the record's tombstone of each key a delete wrote with no refusal and
    no call that names it (`_UNSERVED_DELETES`)."""
    from server.memory.store.rows import identity_key

    return {identity_key(e): int(e["version"]) for e in _read(path, UNSERVED)}


async def _unserved_heads(run: _Apply, entries: list[dict[str, Any]]) -> list[Any]:
    """The copy's head of each entry's key, tombstoned ones included, or None, and the bound
    of what its delete retired of the key's own when the copy may hold any of it
    (`_derived_held`): its search rows, its memory.set chunks and, unless the copy serves
    the key under its other name, whose record it may be, its writer's record of a kind. A
    procedure's runs are its key's, whoever recorded them, and stay."""
    import server.memory.store as memory_repo
    from server.memory.domain.delete_marks import Removed
    from server.memory.domain.memory_types import KIND_TYPES

    keys = [memory_repo.identity_key(e) for e in entries]
    by_key = await memory_repo.memory_rows_by_identity_keys(
        [*keys, *(_other_name_key(key) for key in keys)],
        ch=run.ch,
        sequential=True,
        include_tombstoned=True,
    )
    bounds = []
    for e, key in zip(entries, keys, strict=True):
        version, at, kind = int(e["version"]), to_naive_utc(_at(e["at"])), str(e["memory_type"])
        other = by_key.get(_other_name_key(key))
        own = kind in KIND_TYPES and (other is None or other.tombstoned_at is not None)
        types = {kind: Removed(version, at)} if own else {}
        bounds.append(_Bound(version, False, at, types))
    # Its summaries are not judged here, as under the other name of a memory.delete's key.
    bounded = [({**e, "other_name": True}, b) for e, b in zip(entries, bounds, strict=True)]
    held, _, _ = await _derived_held(run, bounded)
    return [
        (by_key.get(k), b if _entry_at(e) in held else None)
        for k, e, b in zip(keys, entries, bounds, strict=True)
    ]


async def _unserved_delete(run: _Apply, e: dict[str, Any], held: tuple[Any, _Bound | None]) -> str:
    """Name a key the copy serves again at a version a delete removed without serving it
    (`_UNSERVED_DELETES`), once the delete step carried those that went with a version the
    record names (`_other_name`). Which of the key's summaries went with it, those its
    caller was not served, no row tells, so the key is left to the operator. Where the copy
    serves no such version, the rows derived from it that a backup copied before the
    delete, which search serves without a head, are retired as the delete retired them
    (`_unserved_heads`), a later head keeping its own (`retire_headless`): those of a value
    written since an earlier delete of the key that the delete step carried too. The dry
    run counts them less what that step would retire (`_carried_rows`)."""
    from server.memory.app import handlers
    from server.memory.store.rows import identity_key

    key, (head, derived) = identity_key(e), held
    if key in run.failed_keys:
        return "failed: an earlier entry of the key failed; run again"
    carried = key in run.tombstoned
    live = head is not None and head.tombstoned_at is None and not carried
    if not live or int(head.version) >= int(e["version"]):
        left, rows = "skipped: the copy holds a later version", _REMOVED_ROWS
        if not live:
            left, rows = "skipped: deleted in the copy", _DELETED_ROWS
        if head is None and not carried:
            left, rows = "skipped: the copy does not hold the key", _DERIVED_ROWS
        if derived is None:
            return left

        async def retire(bound: _Bound) -> int:
            return await handlers.retire_headless(
                key,
                bound.types,
                version=bound.version,
                before=bound.before,
                checked=False,
                apply=run.apply,
                head=head if live else None,
                summaries=False,
                cleared=bound.cleared,
            )

        async with _removing(run, e):
            found = await retire(derived)
        if found and not run.apply and (rows_gone := _carried_rows(run, key, derived, head)):
            found -= await retire(rows_gone)
        return f"{ISSUED if run.apply else WOULD}, {rows}" if found > 0 else left
    if key in run.deletes_left:
        return "not carried: an earlier line names the key"
    run.unserved_left.add(key)
    return (
        "not carried: a delete removed this version without serving it to its caller, and "
        "the key is left: once the deployment serves, delete the key line "
        f"{run.lines[_entry_at(e)]} of the record names, with `memory.delete` as a caller "
        "that is served it, or with `memory.delete_unreadable` when nobody is"
    )


def _carried_rows(run: _Apply, key: IdentityKey, derived: _Bound, head: Any) -> _Bound | None:
    """Of the rows within `derived`, those the delete step retires by the record's proven
    deletes of `key`, or by one of its other name that it carried here too
    (`_other_name`), the later of the two (`_floor`); every search row of the key when it
    tombstones the copy's live `head`. None when it carries neither."""
    other = _other_name_key(key)
    proven = [key] if key in run.newest else []
    if ("other name", *other) in run.taken:
        proven.append(other)
    if not proven:
        return None
    floor = _floor(run, max(proven, key=lambda k: run.newest[k][0]), derived)
    served = head is not None and head.tombstoned_at is None
    if floor is not None and served and key in run.tombstoned:
        return floor._replace(version=derived.version)
    return floor


def _removes_kept(e: dict[str, Any]) -> bool:
    """Whether a delete entry is a memory.delete's of a person's kept version of its key, by
    the label its row held (`label_scope.holds_kept`): the op removes that version alone,
    its vectors and chunks with it, while another version of the key stays live
    (`handlers._tombstone_key`). A memory.delete_version retires what a delete of any other
    version does, and a clear and a sweep retire none of it."""
    from server.core import label_scope

    rule = _entry_chunks(e)
    label = e.get("label") or {}
    return (
        rule is not None
        and rule.checked is None
        and label_scope.holds_kept(label.get("input_namespaces") or ())
    )


def _kept_keys(path: Path) -> frozenset[tuple[str, ...]]:
    """The keys whose every delete of the record but a clear's or a sweep's, which retire
    nothing of the key's own, removed a kept version (`_removes_kept`), proven or not."""
    from server.memory.store.rows import identity_key

    kept: dict[tuple[str, ...], bool] = {}
    for e in _read(path, "memory_delete"):
        if _removed_types(e):
            key = identity_key(e)
            kept[key] = kept.get(key, True) and _removes_kept(e)
    return frozenset(key for key, only in kept.items() if only)


async def _other_name(run: _Apply, e: dict[str, Any], held: _KeyHead) -> str:
    """For a key a memory.delete removed (`_whole_deletes`), the copy's live version of the
    same identity's key under the other name, below the delete's version (a later one is
    a later write's), tombstoned as the delete tombstoned it with the version it served
    (`handlers._retire_other_names`), when the record holds the store's tombstone of it: a
    version the delete kept, a protected one its caller may not remove, stays. A backup
    taken while both names held a live version, as a rollback leaves them, holds it, and
    once the entry's own version is carried reads would serve it (`labels.pair_of`). Once a
    key, by an entry the record proves; with the apply's trace over that version
    (`_trace`), so an export of the copy reads it as a delete of its own key, and what was
    derived from it retired strictly, as the carry of a delete retires it
    (`carry_tombstone`), the summaries built from the key judged here only when the entry's
    own carry judges none (`_judges_summaries`). A person's kept version there stays, as
    the delete left it (`labels.Pair.others`). One an earlier apply of the record
    tombstoned for the entry is finished while neither its own row nor the entry's says
    so: it gets a `memory.delete` row of its own, as each key an apply tombstones. When the copy
    holds no row there, the store's tombstone, or a later write's live head, the rows
    derived from that version a backup that copied them before the delete holds are retired
    within its bound, as the delete retired them, a later head keeping its own
    (`_paired_bound`, `retire_headless`). The other key is left to its own carry once this
    run tombstoned it, or when the record proves a delete of it as late as this one, or one
    that removes a live head there below it (`_carries_own`). Returns what it removed, for
    the entry's line, or in the dry run would, or ''."""
    import server.memory.store as memory_repo
    from server.memory.app import handlers
    from server.memory.domain.delete_marks import restore_carry_copied
    from server.memory.domain.labels import holds_kept
    from server.memory.store.rows import identity_key

    key, other = identity_key(e), held.other
    taken, paired = ("other name", *key), _other_name_key(key)
    if e.get("unproven") or key not in run.whole or taken in run.taken:
        return ""
    run.taken.add(taken)
    if _carries_own(run, e, paired, other):
        return ""
    live = other is not None and other.tombstoned_at is None
    also = "" if other is None else str(other.memory_id)
    if (derived := held.other_derived) is not None:
        # The store's delete named the version it removed: a later head beside it stays.
        async with _removing(run, e, also="" if live else also):
            found = await handlers.retire_headless(
                paired,
                {},
                version=derived.version,
                before=derived.before,
                checked=False,
                apply=run.apply,
                head=other if live else None,
                summaries=False,
            )
        return _OTHER_ROWS if found else ""
    if other is None:
        return ""
    copied = int(other.version) if live else restore_carry_copied(other.source_trace)
    if copied is None or (live and (copied >= run.whole[key][0] or holds_kept(other))):
        return ""
    if live and run.unserved.get(paired, 0) <= copied:
        return ""  # the store wrote no tombstone of it: it kept the version
    if live and paired in run.tombstoned:
        return ""  # this run tombstoned it since the batch's read
    finished = held.carried or held.other_carried
    if not live and (finished or other.source_trace != _trace(run, e, copied)):
        return ""
    if not run.apply:
        if live:
            run.tombstoned.add(paired)  # for a later entry of that key (`_key_delete`)
        return _OTHER_NAME if live else ""
    before, types = run.deleted[key]
    kinds = run.swept.get(key, {})
    own = {
        "cleared": _cleared_only(run, key),
        "own_type": not _head_cleared(run, key, copied),
        "summaries": not _judges_summaries(run, e, held),
    }
    try:
        async with _removing(run, e, also=also):
            if not live:
                await handlers.retire_tombstoned(
                    other, before=before, types=types, swept=kinds, **own
                )
            else:
                version = (str(other.memory_id), copied)
                await memory_repo.keep_history_row(paired, *version, ch=run.ch)
                trace = _trace(run, e, copied)
                await handlers.carry_tombstone(
                    other,
                    expire_reason="",
                    trace=trace,
                    before=before,
                    types=types,
                    swept=kinds,
                    **own,
                )
        if own["summaries"]:
            run.judging.add(paired)
        await _audit_deleted(paired, other)
    except Exception:  # raised as it is: the other key's head may have moved meanwhile
        run.failed_keys.add(paired)  # so a later entry of that key fails too, to run again
        raise
    if not live:
        return ""
    run.tombstoned.add(paired)  # for a later entry of that key (`_key_delete`)
    return _OTHER_NAME


def _carries_own(run: _Apply, e: dict[str, Any], paired: IdentityKey, other: Any) -> bool:
    """Whether the record proves a memory.delete of `paired`, the other name's key, whose
    carry removes what the copy holds there as the entry's delete removed it (`_key_delete`):
    a live head below that delete's version, or, when that delete is at least as late as
    the entry's, no row, or a tombstone but one an earlier apply of the record wrote for the
    entry's key, which the entry's carry finishes (`_other_name`)."""
    from server.memory.domain.delete_marks import restore_carry_copied
    from server.memory.store.rows import identity_key

    whole = run.whole.get(paired)
    if whole is None:
        return False
    if other is not None and other.tombstoned_at is None:
        return int(other.version) < whole[0]
    if other is not None and (copied := restore_carry_copied(other.source_trace)) is not None:
        if other.source_trace == _trace(run, e, copied):
            return False
    return whole[0] >= run.whole[identity_key(e)][0]


def _judges_summaries(run: _Apply, e: dict[str, Any], held: _KeyHead) -> bool:
    """Whether the carry of the entry, one the record proves, judges the summaries built
    from its key: it tombstones the copy's head, or finishes an earlier apply's tombstone
    of it (`_carried`)."""
    from server.memory.store.rows import identity_key

    head = held.head
    if head is None or identity_key(e) in run.tombstoned:
        return False
    if head.tombstoned_at is not None:
        return _own_tombstone(run, e, head) and not held.carried
    return int(head.version) <= _removed(e)


async def _key_delete(run: _Apply, e: dict[str, Any], held: _KeyHead) -> str:
    """The copy's head of the key tombstoned, when the delete removed its version, with the
    apply's trace and no announcement. The refusal step writes the refusal the delete
    recorded. A lock the copy holds is passed over: the delete was admitted once the lock
    was lifted, which the restore lost. A tombstone an earlier apply of the record wrote
    for the entry and stopped after is finished."""
    from server.memory.domain import lock
    from server.memory.store.rows import identity_key

    head, carried, derived = held.head, held.carried, held.derived
    if head is None:
        return await _headless(run, e, held)
    # An unproven entry's bound is above every delete of the key the record proves
    # (`_bound`): what an earlier one of them retired leaves its rows to count.
    if identity_key(e) in run.tombstoned and not (e.get("unproven") and derived is not None):
        return "skipped: deleted in the copy"
    if head.tombstoned_at is not None:
        if not _record_tombstone(run, e, head) or (e.get("unproven") and derived is not None):
            return await _headless(run, e, held, deleted=True)
        if carried or not _own_tombstone(run, e, head):
            return "skipped: deleted in the copy"
        return await _carried(run, e, head, finish=True)
    if int(head.version) > _removed(e):
        return await _later_head(run, e, held)
    if e.get("unproven"):
        if derived is not None:  # a delete the record proves removes the head (`_bound`)
            return await _headless(run, e, held, deleted=True)
        newest = run.newest.get(identity_key(e))
        if newest is not None and _removed(_as_entry(newest)) >= int(head.version):
            return "skipped: a delete of the key the record proves removes the copy's head"
        run.deletes_left.add(identity_key(e))
        line = run.lines[_entry_at(e)]
        return (
            "not carried: no mark and no call of its writer's in the store's audit log proves "
            "it a delete, and an expiry or a supersession keeps a value another key's delete "
            f"refused: the key is left; delete the key line {line} of the record names if its "
            "writer did"
        )
    over = " over the copy's lock" if lock.effective_mode(head) else ""
    return await _carried(run, e, head, finish=False) + over


async def _headless(
    run: _Apply, e: dict[str, Any], held: _KeyHead, *, deleted: bool = False
) -> str:
    """A delete of a key the copy holds no live row of (`_unheaded`): what a backup that
    copied loom.memory before the key was written holds derived from it, or, under a
    tombstone the store wrote (`deleted`), one that copied the derived tables before the
    delete and loom.memory after, retired as the record's deletes of the key retired it
    (`retire_headless`): below the tombstone of the one that removed the newest version,
    by the time of the last and the types of the rows they removed (`_bound`), when the
    batch's read found any may be held (`derived`). Once a key: a later entry of it finds
    that done, in the dry run as in the apply. An entry the record does not prove leaves
    them, as it leaves a head: it counts those its own delete would retire and, when the
    copy holds any, names its line for the operator to carry. A summary built from the key
    that the copy holds tombstoned is removed whatever removed the key: its live search
    rows go either way (`summarized`). One it holds live, that the delete removed the source
    of and left to judge there, is judged as the delete did (`_Unjudged`)."""
    from server.memory.app import handlers
    from server.memory.store.rows import identity_key

    key = identity_key(e)
    left = "skipped: deleted in the copy" if deleted else "skipped: the copy does not hold the key"
    if key in run.failed_keys:
        return "failed: an earlier entry of the key failed; run again"
    unproven = bool(e.get("unproven"))
    derived = held.derived
    if derived is None or (key in run.tombstoned and not unproven):
        return left
    if unproven:
        return await _unproven_rows(run, e, derived, held.summarized, left=left)
    async with _removing(run, e):
        if run.apply:  # first: a run again that finds the rows writes it again
            await _keep_delete(run, e)
        found = await handlers.retire_headless(
            key,
            derived.types,
            version=derived.version,
            before=derived.before,
            checked=derived.checked,
            apply=run.apply,
            summaries=held.summarized,
            unjudged=_to_judge(run, e, held),
            cleared=derived.cleared,
            whole_by=derived.whole_by,
            swept=derived.swept,
        )
    run.tombstoned.add(key)
    if not found:
        return left
    return f"{ISSUED if run.apply else WOULD}, {_DELETED_ROWS if deleted else _DERIVED_ROWS}"


def _to_judge(run: _Apply, e: dict[str, Any], held: _KeyHead) -> frozenset[IdentityKey]:
    """The live summaries the entry's delete left to judge (`_Unjudged`), each once a key: a
    later head's every delete finds them."""
    from server.memory.store.rows import identity_key

    if held.unjudged is None:
        return frozenset()
    key = identity_key(e)
    judged = {s for s in held.unjudged.before if (key, s) not in run.judged}
    run.judged.update((key, s) for s in judged)
    return frozenset(judged)


async def _summaries_left(run: _Apply) -> dict[IdentityKey, tuple[int, frozenset[str]]]:
    """Those of the run's doubtful summaries (`_Unjudged.after`) that no entry of it judged
    or removed: in an apply, those the copy still holds live at the version read then. A
    dry run writes nothing, so it leaves out those an entry would judge, or delete by their
    own key, and may list one a delete of a source the copy holds live, or an erasure,
    would take."""
    import server.memory.store as memory_repo

    if not run.apply:
        settled = {s for _, s in run.judged} | run.tombstoned
        return {s: held for s, held in run.doubtful.items() if s not in settled}
    if not run.doubtful:
        return {}
    heads = await memory_repo.memory_rows_by_identity_keys(
        list(run.doubtful), ch=run.ch, sequential=True
    )
    return {
        s: held
        for s, held in run.doubtful.items()
        if s in heads and int(heads[s].version) == held[0]
    }


async def _unflagged(run: _Apply) -> dict[IdentityKey, tuple[int, frozenset[str]]]:
    """The live summaries an apply left unflagged when it judged them by a delete the record
    proves, each with its version and the deleted keys it was built from: the write fence
    refuses to write again one that quotes a value a delete refused
    (`downgrade_consolidated_dependents`). Read from the copy as the run leaves it, so each
    later apply names one until it goes, but for one of a delete from before the backup, or
    written while the delete ran, which only the apply that tombstones the key names. A dry
    run, which judges none, names none."""
    import server.memory.store as memory_repo
    from server.core.naming import target_of

    if not run.apply:
        return {}
    # A delete from before the backup judged its summaries there (`_unjudged`), and one that
    # failed here has still to judge them. One whose key this run tombstoned judged every
    # live one, whatever its version.
    bounds = [
        (key, max(d.version for d in types.values()))
        for key, (at, types) in run.deleted.items()
        if types
        and key not in run.apart
        and key not in run.failed_keys
        and as_aware_utc(at) >= run.since
    ] + [(key, sys.maxsize) for key in run.judging]
    judged: dict[str, dict[tuple[str, str], int]] = {}
    for key, below in bounds:
        source, by_source = (target_of(key[1]), key[5]), judged.setdefault(key[0], {})
        by_source[source] = max(by_source.get(source, 0), below)
    left: dict[IdentityKey, tuple[int, frozenset[str]]] = {}
    for org, by_source in judged.items():
        for part in batched(sorted(by_source), _BATCH):
            sources: dict[IdentityKey, set[str]] = {}
            for s in await _summaries(run, org, set(part)):
                open_ = not (s.gone or s.redacted or s.flagged)
                if open_ and s.version < by_source.get(s.source, 0):
                    sources.setdefault(s.key, set()).add(s.source[1])
            for k, version in (await memory_repo.refused_heads(list(sources), ch=run.ch)).items():
                _, held = left.get(k, (version, frozenset()))
                left[k] = (version, held | sources[k])
    return left


async def _keep_delete(
    run: _Apply, e: dict[str, Any], *, below: int | None = None, write: bool = True
) -> bool:
    """The tombstone of the record's newest delete of a key whose deleted value the copy
    holds no live row of, with a sweep's marker for a sweep's, written into its history
    alone before the rows derived from that value are retired, with the trace the apply's
    tombstone over a head names (`_trace`), over none: a later export of the copy reads
    the delete, with its bound, from it, so a restore of the same backup again and an
    apply of that record retire those rows again. The copy may hold no row of the key, its
    tombstone, which no call in its audit log may prove, or a later head, which the
    tombstone stays `below`, above the newest version the delete removed
    (`keep_history_tombstone`). A run again after a failed retire finds the rows and the
    tombstone, which it leaves. The tombstone holds no value. Returns whether the copy
    holds it, or in the dry run or without `write` would: no version below the head may
    be free."""
    import server.memory.store as memory_repo
    from server.memory.store.rows import identity_key

    key = identity_key(e)
    row = run.newest_rows[key]
    return await memory_repo.keep_history_tombstone(
        key,
        row.memory_id,
        run.newest[key][0],
        memory_type=row.memory_type,
        expire_reason=row.swept,
        at=run.deleted[key][0],
        trace=_trace(run, e, 0),
        below=below,
        removed=_removed(_as_entry(run.newest[key])),
        actor=row.actor,
        source_class=row.source_class,
        label=row.label,
        apply=run.apply and write,
        ch=run.ch,
    )


async def _unproven_rows(
    run: _Apply,
    e: dict[str, Any],
    derived: _Bound,
    summarized: bool,
    *,
    left: str,
    head: Any = None,
) -> str:
    """An entry the record does not prove whose value the copy holds no live row of: the
    rows derived from it that only its own delete removed (`_floor`), counted and left,
    its line named for the operator; the live search rows of a summary built from the key
    that the copy holds tombstoned retired, as that tombstone removed it (`summarized`);
    `left` when it holds neither. `head` is a later live head of the key, which keeps its
    own."""
    import server.memory.store as memory_repo
    from server.memory.app import handlers
    from server.memory.store.rows import identity_key

    key = identity_key(e)

    async def count(bound: _Bound) -> int:
        return await handlers.retire_headless(
            key,
            bound.types,
            version=bound.version,
            before=bound.before,
            checked=bound.checked,
            apply=False,
            head=head,
            summaries=False,
            cleared=bound.cleared,
            whole_by=bound.whole_by,
            swept=bound.swept,
        )

    found = await count(derived)
    if found and (floor := _floor(run, key, derived)) is not None:
        found -= await count(floor)
    # Tombstones of search rows alone, as that summary's own tombstone retired them: no
    # removal the guard watches, and no record of the delete this entry leaves.
    retired = summarized and await memory_repo.retire_tombstoned_dependents(
        key[0], key[1], key[5], ch=run.ch, apply=run.apply
    )
    done = f"{ISSUED if run.apply else WOULD}, {_SUMMARY_ROWS}" if retired else ""
    if found <= 0:
        return done or left
    run.deletes_left.add(key)
    line = run.lines[_entry_at(e)]
    also = f"; {done}" if done else ""
    advice = (
        "they are left beside the copy's later head"
        if head is not None
        else "if its writer deleted it, write the key again and delete it"
    )
    return (
        "not carried: no mark and no call of its writer's in the store's audit log proves "
        "it a delete, and an expiry or a supersession keeps a value another key's delete "
        f"refused: the rows derived from the key are left; {advice}, line {line} of the "
        f"record names it{also}"
    )


async def _later_head(run: _Apply, e: dict[str, Any], held: _KeyHead) -> str:
    """A delete of a key whose live head in the copy is a later write: the head stays, as
    the delete never removed it, and what a backup that copied the derived tables before
    the delete and loom.memory after holds of the value it removed is retired within the
    delete's own bound (`retire_headless`, which keeps the head's chunks), when the
    batch's read found any may be held (`derived`), after the delete's tombstone is kept
    in the copy's history below the head (`_keep_delete`). With none held only whether it
    could be is read: a run that retired them may have kept none, which an export of the
    copy then lacks. A proven delete of the key that removes the head needs none: its
    tombstone over the head names it (`_carried`)."""
    from server.memory.app import handlers
    from server.memory.store.rows import identity_key

    head, derived = held.head, held.derived
    later = "skipped: the copy holds a later version"
    if e.get("unproven"):
        if derived is None:
            return later
        return await _unproven_rows(run, e, derived, held.summarized, left=later, head=head)
    key = identity_key(e)
    removes_head = _removed(_as_entry(run.newest[key])) >= int(head.version)
    found = 0
    if derived is None:
        # Read once a key: every entry of it keeps the same newest delete's tombstone.
        if not removes_head and (key, int(head.version)) not in run.keepable:
            below = int(head.version)
            run.keepable[(key, below)] = await _keep_delete(run, e, below=below, write=False)
        kept = removes_head or run.keepable[(key, int(head.version))]
    else:
        async with _removing(run, e):
            # Below the later head; the dry run reads whether a version is free there.
            kept = removes_head or await _keep_delete(run, e, below=int(head.version))
            found = await handlers.retire_headless(
                key,
                derived.types,
                version=derived.version,
                before=derived.before,
                checked=derived.checked,
                apply=run.apply,
                head=head,
                summaries=held.summarized,
                unjudged=_to_judge(run, e, held),
                cleared=derived.cleared,
                whole_by=derived.whole_by,
                swept=derived.swept,
            )
    status = f"{ISSUED if run.apply else WOULD}, {_REMOVED_ROWS}" if found else later
    if kept:
        return status
    run.unkept.add(key)
    return f"{status}; {_UNKEPT}"


async def _carried(run: _Apply, e: dict[str, Any], head: Any, *, finish: bool) -> str:
    """The carry of a delete: `head` tombstoned, once its history row is written where the
    copy lacks it, or with `finish` the rows derived from the value an earlier apply's
    tombstone `head` removed retired, each write strict, then the row of the op the
    tombstone came from. A sweep's is written once the step ends (`_sweeps_audited`)."""
    import server.memory.store as memory_repo
    from server.memory.app import handlers
    from server.memory.domain.delete_marks import restore_carry_copied
    from server.memory.store.rows import identity_key

    if not run.apply:
        run.tombstoned.add(identity_key(e))  # for a later delete of the key
        return f"{WOULD}: finish an earlier apply's tombstone" if finish else WOULD
    # What the deletes retired is bounded by their time, and their records and runs by the
    # types of the rows they removed, each by its own last delete: a copy's head older than
    # them may be of another type. A sweep retired a kind's records alone (`kinds`).
    # None of them go for a kept version beside another live version of its key (`apart`).
    key = identity_key(e)
    before, removed = run.deleted[key]
    types, apart = _types_gone(run, key, removed), key in run.apart
    cleared = _cleared_only(run, key)
    # The copy's head, which an earlier apply's tombstone names: when a clear removed it
    # first, its own type's records stay, and the summaries built from the key stay unless
    # a delete but a clear's removed it or a later row, which downgraded them by the key.
    copied = int(restore_carry_copied(head.source_trace) or 0) if finish else int(head.version)
    typed = any(not clear for version, clear in run.removals.get(key, []) if version >= copied)
    own = {
        "cleared": cleared,
        "own_type": not apart and not _head_cleared(run, key, copied),
        "summaries": typed and not apart,
    }
    kinds = run.swept.get(key, {})
    async with _removing(run, e):
        if finish:
            await handlers.retire_tombstoned(head, before=before, types=types, swept=kinds, **own)
        else:
            # The head's history row first, which a backup may lack (`keep_history_row`): a
            # redaction of its version the record carries reaches it there, and the
            # tombstone, which copies its text and names the version in its trace (`_trace`).
            at = (str(head.memory_id), int(head.version))
            await memory_repo.keep_history_row(key, *at, ch=run.ch)
            trace = _trace(run, e, int(head.version))
            marker = str(e["swept"])  # a sweep's, or none for a delete's
            await handlers.carry_tombstone(
                head,
                expire_reason=marker,
                trace=trace,
                before=before,
                types=types,
                swept=kinds,
                **own,
            )
    run.tombstoned.add(key)
    if own["summaries"]:
        run.judging.add(key)
    if (sweep := _sweep(e)) is not None:
        run.sweeps.add(sweep)
    else:
        await _audit_deleted(key, head)
    return f"{ISSUED}: finished an earlier apply's tombstone" if finish else ISSUED


async def _audit_deleted(key: tuple[str, ...], head: Any) -> None:
    """The `memory.delete` audit row of `key`, whose `head` an apply tombstoned, once every
    row derived from it is retired. Strict: the row says the carry finished, and a later
    apply trusts it (`_CARRIED_BY_APPLY`)."""
    from server.memory.api.models_crud import MemoryDeleteInput

    org, namespace, agent, user_id, session_id, memory_key = key
    who = {"org": org, "namespace": namespace, "agent": agent}
    who |= {"user_id": user_id, "session_id": session_id, "memory_key": memory_key}
    await _audit("memory.delete", org, namespace, MemoryDeleteInput(**who), strict=True, row=head)


def _delete_failed(run: _Apply, e: dict[str, Any]) -> None:
    """An entry that failed, its batch's read included: a later entry of its key fails
    too, and its sweep gets no row this run, which would say each of its tombstones
    finished."""
    from server.memory.store.rows import identity_key

    run.failed_keys.add(identity_key(e))
    if (sweep := _sweep(e)) is not None:
        run.failed_sweeps.add(sweep)


async def _sweeps_audited(run: _Apply) -> int:
    """One `blacklist.sweep` row for each sweep whose tombstones this run wrote or finished
    with none failed, those of the namespace's derived shadow included, as the op writes
    one a call: it says they finished. Returns how many rows failed."""
    from server.core.error_summary import error_with_code
    from server.memory.api.models_blacklist import BlacklistSweepInput

    failed = 0
    for org, namespace, pattern_id in sorted(run.sweeps - run.failed_sweeps):
        sweep_input = BlacklistSweepInput(org=org, namespace=namespace, pattern_id=pattern_id)
        try:
            await _audit("blacklist.sweep", org, namespace, sweep_input, strict=True)
        except Exception as e:  # noqa: BLE001 — one sweep's row must not stop the rest
            print(f"  sweep {pattern_id} ({org}/{namespace}): failed: {error_with_code(e)}")
            failed += 1
    return failed


async def _versions(run: _Apply, entries: list[dict[str, Any]]) -> list[Any]:
    """Whether the copy holds each entry's version, its `redacted_at` when it does,
    whether it is a key's live head in the copy, with the hash of the value it serves and,
    of what a redaction clears beside the value, whether it holds quotes and terms and
    the digest of each, and whether an apply's redaction of it ended since the export, or
    an apply wrote its row since (`applied`). A head whose history row the copy lacks is
    held by its own row, with its own mark (`history` False). A version held only by the
    row an apply wrote of a version its copy lacked is `kept`."""
    from server.core.ch_params import chunks
    from server.memory.domain.delete_marks import REDACTION_MARK, RESTORE_CARRY_TRACE
    from server.memory.store import redaction
    from server.memory.store.sql import SERVED_VALUE

    held: dict[tuple[str, str, int], dict[str, Any]] = {}
    ended: dict[tuple[str, str, int], datetime] = {}
    labelled: dict[tuple[str, str, int], Any] = {}
    marks = {"carried": RESTORE_CARRY_TRACE, "kept": REDACTION_MARK}
    for org, part in _by_org(entries):
        pairs = sorted({(str(e["memory_id"]), int(e["version"])) for e in part})
        for chunk in chunks(pairs):
            params = {"org": org, "pairs": chunk}
            for r in await run.ch.query_all(_COPY_VERSIONS, params=params | marks):
                at = (org, str(r["mid"]), int(r["version"]))
                row = {"redacted_at": r["redacted_at"], "kept": bool(r["kept"])}
                held[at] = row | {"head": False, "history": True}
                labelled[at] = r
            heads = _COPY_HEADS.format(
                served=SERVED_VALUE,
                holds_quotes=redaction.HOLDS_QUOTES,
                holds_terms=redaction.HOLDS_TERMS,
                quotes=redaction.QUOTES_DIGEST,
                terms=redaction.TERMS_DIGEST,
            )
            for r in await run.ch.query_all(heads, params=params):
                if (at := (org, str(r["mid"]), int(r["version"]))) not in held:
                    held[at] = {"redacted_at": r["redacted_at"], "history": False, "kept": False}
                    labelled[at] = r
                held[at] |= {
                    "head": True,
                    "head_value": _value_sha(r["served"]),
                    "holds_quotes": bool(r["holds_quotes"]),
                    "holds_terms": bool(r["holds_terms"]),
                    "quotes": str(r["quotes"]),
                    "terms": str(r["terms"]),
                }
            since_export = params | {"exported": to_naive_utc(run.exported)}
            for r in await run.ch.query_all(_REDACTED_BY_APPLY, params=since_export):
                ended[(org, str(r["mid"]), int(r["version"]))] = as_aware_utc(r["last"])
    for at, r in labelled.items():
        if label := {c: r[c] for c in _LABEL_COLUMNS if r.get(c)}:
            run.labels[at] = label
    for at, row in held.items():
        last, marked = ended.get(at), as_aware_utc(row["redacted_at"])
        row["done"] = last is not None and marked is not None and last >= marked
        row["applied"] = last is not None
    return [held.get((str(e["org"]), str(e["memory_id"]), int(e["version"]))) for e in entries]


def _by_org(entries: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for e in entries:
        groups.setdefault(str(e["org"]), []).append(e)
    return list(groups.items())


async def _redaction(run: _Apply, e: dict[str, Any], held: Any) -> str:
    """The version scrubbed again with the reason and actor it was scrubbed with, past the
    op's gates, as `loom reconcile` replays a redaction. When the copy serves it as the
    key's head, the write that replaced it lost with the restore, it is scrubbed in place
    with its derived rows, unless the store's head still serves its text, which a
    redaction leaves: then only what the redaction cleared beside the value that the
    store's head does not hold the same of, the version's typed records it deleted, the
    shared copies the record names, and the key's cached answers, precedents and change
    requests, which it deleted whatever it cleared, on every apply (`_scrub_beside`). When
    the copy does not hold the version, what its key and text select (`_absent_version`).
    Each path deletes the change requests the store's redactions of the key deleted, once
    a key (`_asked_through`)."""
    import server.memory.store as memory_repo
    from server.memory.app.curation import redact_version_with_copies

    org, memory_id, version = str(e["org"]), str(e["memory_id"]), int(e["version"])
    # A run that wrote the row of a version its copy lacked and stopped before its
    # `memory.redact` row scrubs again what it reaches.
    if held is None or (held["kept"] and not held["done"]):
        return await _absent_version(run, e)
    redacted = held["redacted_at"] is not None
    # Scrubbed by an earlier entry's call in this run, read in a later batch, and not
    # ended by an apply's row yet.
    if redacted and not held["done"] and (org, memory_id, version) in run.scrubbed:
        return await _scrubbed_with_earlier(run, e)
    again = _scrub_again(run, e, held)
    if not again and redacted:
        await _keep_history(run, e, held)
        return "skipped: redacted in the copy"
    if not again and not run.apply and _listed_as_copy(run, e, held):
        return SCRUBBED_WITH
    keeps = bool(e["head_keeps"]) or bool(
        e["head_value"] and held.get("head_value") == e["head_value"]
    )
    if held["head"] and keeps:
        quotes = held["holds_quotes"] and held["quotes"] != e["head_quotes"]
        terms = held["holds_terms"] and held["terms"] != e["head_terms"]
        head = await memory_repo.find_history_target(org, memory_id, version, ch=run.ch)
        if head is None:
            return _NOT_HELD
        records = await _records_dropped(run, e, head)
        return await _scrub_beside(run, e, head, held, quotes=quotes, terms=terms, records=records)
    if not run.apply:
        run.redactions.add(_call(e))
        run.cleared_keys.add((org, str(e["memory_key"])))  # the call deletes its caches
        run.taken.update(_taken_by(e))  # and scrubs what its key and text select
        _take_requests(run, e)  # and the change requests on the key
        await _call_takes(run, e, held)  # and the records and shared copies it reaches
        return WOULD
    # Read again: a redaction an earlier entry ran scrubbed its copies on the key too. The
    # read prefers any marked row of the version, and the copy can hold one beside the
    # unmarked row its history serves, so only this run's own call ends the version here.
    target = await memory_repo.find_history_target(org, memory_id, version, ch=run.ch)
    if target is None:
        return _NOT_HELD
    if target.redacted_at is not None and not again and (org, memory_id, version) in run.scrubbed:
        return await _scrubbed_with_earlier(run, e)
    reason, by = _attribution(e, run.actors)
    used: set[tuple[str, int]] = set()  # the shared copies the call takes
    out, copies = await redact_version_with_copies(
        org,
        target,
        version,
        memory_id=memory_id,
        reason=reason,
        redacted_by=by,
        gated=False,
        scrub_head=held["head"],
        announce=False,
        restored=True,
        shared_carried=_shared_left(run, e),
        shared_bounds=run.shared.get(_entry_key(e), []),
        kept_records=e["head_records"],
        shared_used=used,
        requests_through=_asked_through(run, e),
        requests_kept=_asked_kept(run, e),
        shared_promoted_by=_promoted_by(e),
        shared_kept=run.shared_kept.get(_entry_key(e)),
        reason_mark=_reason_mark(e),
        stated_only=_stated_only(e),
    )
    _take_requests(run, e)  # the call deleted the key's
    _take_shared(run, used, e)
    if out.refused_head:  # a head the batch's read did not see
        return "failed: the version is the copy's head since it was read; run again"
    built = await memory_repo.profile_versions_built_from(
        org, target.namespace, target.user_id, memory_id, ch=run.ch
    )
    versions = [(memory_id, v) for v in (version, *copies)] + built
    run.scrubbed.update((org, str(m), int(v)) for m, v in versions)
    run.cleared_keys.add((org, target.memory_key))  # the call deleted its caches
    run.taken.update(_taken_by(e))  # and scrubbed what its key and text select
    await _keep_history(run, e, held, target)
    await _redacted(run, e, run.shared.get(_entry_key(e), []))
    return ISSUED


async def _keep_history(
    run: _Apply, e: dict[str, Any], held: dict[str, Any], target: HistoryTarget | None = None
) -> None:
    """The version's history row, when the copy holds the version as a head without one,
    as the head holds it now (`keep_history_row`): a later export reads its mark, or the
    head an apply kept, from that row alone (`_REDACTIONS`, `_KEPT_HEADS`), once a later
    write replaced the head too."""
    import server.memory.store as memory_repo

    if not run.apply or not held["head"] or held["history"]:
        return
    org, memory_id, version = str(e["org"]), str(e["memory_id"]), int(e["version"])
    target = target or await memory_repo.find_history_target(org, memory_id, version, ch=run.ch)
    if target is not None:
        await memory_repo.keep_history_row(_target_key(org, target), memory_id, version, ch=run.ch)


async def _scrub_beside(
    run: _Apply,
    e: dict[str, Any],
    target: HistoryTarget,
    held: dict[str, Any],
    *,
    quotes: bool,
    terms: bool,
    records: list[str],
) -> str:
    """The copy's head, a version the store redacted while its own head serves the same
    value: the value stays, and of what the redaction cleared beside it, its quotes
    (evidence, rejection reason and set-aside note) and its terms, which equal values need
    not share, the part the copy's head holds other than the store's head is cleared, and
    the typed `records` of the version it deleted are deleted. The shared copies of its
    key the record names as the store's redaction scrubbed are scrubbed whatever the head
    keeps (`scrub_recorded_shared`): the store's head is no promotion. The cached answers
    and precedents of the key and of those copies' keys, and the change requests on the
    key the store's redactions of it deleted (`_asked_through`), go with none of those
    left: a copy holds those of its backup. The version's
    `memory.redact` row, naming those shared copies, is written before the head's rows,
    which a run again reads: a repeated row is harmless, a missing one is not, and a later
    export carries the head and the copies by it (`_KEPT_HEADS`, `_APPLY_SHARED`). A run
    after an apply of the record wrote that row (`applied`), which leaves nothing to clear
    and finds no cache nor change request to delete nor a shared copy holding text, issues
    nothing: a restore of the cache tables alone brings back caches it deletes again. A
    head whose history row the copy lacks gets one, as the head holds it once cleared
    (`_keep_history`). The dry run counts the caches, the change requests and the shared
    copies, and lists what it would issue as the apply decides it."""
    import server.memory.store as memory_repo
    from server.memory.app.curation import (
        purge_change_requests,
        record_schemas,
        redaction_removal,
        scrub_recorded_shared,
    )

    org, memory_id, version = str(e["org"]), str(e["memory_id"]), int(e["version"])
    key, home = _target_key(org, target), _home_key(e)
    run.taken.update(("record", *home, r) for r in records)  # a later entry's are gone
    # The shared copies the store holds scrubbed go whatever the head keeps.
    entry, sha = _entry_key(e), str(e["sha"])
    shared_left, bounds = _shared_left(run, e), run.shared.get(entry, [])
    used: set[tuple[str, int]] = set()
    shared, copy_keys = False, set[str]()
    if shared_left:
        shared, copy_keys = await scrub_recorded_shared(
            entry, sha, apply=False, carried=shared_left, bounds=bounds, used=used
        )
    _take_shared(run, used, e)
    cached = [target.memory_key, *sorted(copy_keys - {target.memory_key})]
    # Counted first: a run again that finds nothing to clear writes no record.
    removed = False
    for cache_key in cached:
        removed = await _key_caches(run, org, cache_key, count=True) or removed
    through = _asked_through(run, e)
    kept = _asked_kept(run, e)
    asked = _take_requests(run, e) and await purge_change_requests(
        key, apply=False, through=through, kept=kept, ch=run.ch
    )
    if held["applied"] and not (quotes or terms or records or removed or shared or asked):
        await _keep_history(run, e, held, target)  # an earlier run stopped before it
        return "skipped: the copy's head, whose text the store's head still serves"
    if not run.apply:
        return f"{WOULD}, {_VALUE_KEPT}"
    async with redaction_removal(org, target, memory_id, version):
        for cache_key in cached:
            await _key_caches(run, org, cache_key)
        await _redacted(run, e, bounds)
        if shared:
            await scrub_recorded_shared(entry, sha, apply=True, carried=shared_left, bounds=bounds)
        if asked:
            await purge_change_requests(key, apply=True, through=through, kept=kept, ch=run.ch)
        if records:
            await _purge_records(run, home, records, record_schemas(target))
        if quotes or terms:
            await memory_repo.scrub_beside_value(
                key, memory_id, version, quotes=quotes, terms=terms, ch=run.ch
            )
        await _keep_history(run, e, held, target)
    return f"{ISSUED}, {_VALUE_KEPT}"


async def _absent_version(run: _Apply, e: dict[str, Any]) -> str:
    """A redaction of a version the copy does not hold. A backup that copied the memory
    tables before the version was written, and other tables after, can hold rows of its
    text that the store's redaction scrubbed: those `memory.redact` takes by the key or by
    the text rather than by the version's rows, which the entry's identity and hash select
    (`scrub_absent_version`: the key's search, chunk and code-link rows, the shared copies
    of the text promoted from it and those the record names, the suggestions bound to the
    text and the facts stated beside it), the typed records it deleted (`_absent_records`),
    the change requests on the key it deleted (`_asked_through`), and the cached answers and
    precedents of the key and of those copies' keys; the dry run counts them. The apply
    keeps the version's row first (`_keep_redaction`), and a later one finds the version
    redacted, or scrubs again when this one stopped before its `memory.redact` row. What
    an earlier entry of this run took, or would have, is not counted again."""
    from server.memory.app.curation import (
        purge_change_requests,
        redaction_removal_of,
        scrub_absent_version,
    )

    org, memory_key = str(e["org"]), str(e["memory_key"])
    who = _entry_key(e)[1:5]
    removal = (
        redaction_removal_of(org, *who, str(e["memory_id"]), int(e["version"]))
        if run.apply
        else nullcontext()
    )
    async with removal:
        if run.apply:  # first: a run again finds it and scrubs again, until the row below
            await _keep_redaction(run, e)
        found, keys = False, set[str]()
        derived, shared, suggestions, operands = (u not in run.taken for u in _taken_by(e))
        if derived or shared or suggestions or operands:
            used: set[tuple[str, int]] = set()
            found, keys = await scrub_absent_version(
                _entry_key(e),
                str(e["memory_id"]),
                str(e["sha"]),
                apply=run.apply,
                derived=derived,
                shared=shared,
                suggestions=suggestions,
                operands=operands,
                shared_carried=_shared_left(run, e),
                shared_bounds=run.shared.get(_entry_key(e), []),
                shared_used=used,
                shared_promoted_by=_promoted_by(e),
                shared_kept=run.shared_kept.get(_entry_key(e)),
            )
            run.taken.update(_taken_by(e))
            _take_shared(run, used, e)
        found = await _absent_records(run, e) or found
        if _take_requests(run, e):
            through = _asked_through(run, e)
            asked = await purge_change_requests(
                _entry_key(e), apply=run.apply, through=through, kept=_asked_kept(run, e), ch=run.ch
            )
            found = asked or found
        for key in [memory_key, *sorted(keys - {memory_key})]:
            found = await _key_caches(run, org, key) or found
    if run.apply:
        await _redacted(run, e)  # the redaction ended: a later run finds it redacted
    return f"{ISSUED if run.apply else WOULD}, {_KEY_ROWS if found else _ROW_ONLY}"


async def _keep_redaction(run: _Apply, e: dict[str, Any]) -> None:
    """The redacted version's history row, which the copy lacks, written as the redaction
    leaves it before what the copy holds of its text is scrubbed, with the record schemas
    of its typed records and the shared copies of its key the record names, which the copy
    may hold no row of, in its trace; once they are scrubbed, the version's
    `memory.redact` row says the redaction ended (`_absent_version`). A later export of
    the copy reads the redaction and those bounds from it (`_REDACTIONS`,
    `_scrubbed_shared`), so a restore of the same backup again and an apply of that record
    scrub that text again; a later apply of this record finds the version redacted, or,
    when the run stopped before that row, scrubs again (`_redaction`)."""
    import server.memory.store as memory_repo
    from server.memory.domain.delete_marks import CarriedRedaction, restore_carry_redaction_trace

    shared = tuple((str(k), int(v), int(n)) for k, v, n in run.shared.get(_entry_key(e), []))
    carried = CarriedRedaction(tuple(sorted(map(str, e.get("record_schemas") or []))), shared)
    await memory_repo.keep_history_redaction(
        _entry_key(e),
        str(e["memory_id"]),
        int(e["version"]),
        content_sha256=str(e["sha"]),
        at=_naive(e["at"]),
        reason=str(e["redaction_reason"]),
        trace=restore_carry_redaction_trace(run.record, carried),
        actor=str(e["actor"]),
        source_class=str(e["source_class"]),
        label=e.get("label"),
        ch=run.ch,
    )


def _shared_left(run: _Apply, e: dict[str, Any]) -> list[tuple[str, int, int]]:
    """The shared copies of the entry's key the store holds scrubbed, as the record names them,
    (key, version, next shared version), less those an earlier entry of this run took, or
    would have: they are the key's, which each of its entries reaches."""
    return [c for c in run.shared.get(_entry_key(e), []) if _copy_taken(e, c[:2]) not in run.taken]


def _take_shared(run: _Apply, used: set[tuple[str, int]], e: dict[str, Any]) -> None:
    """The copies a scrub took of those `_shared_left` gave it (`shared_used`), taken."""
    run.taken.update(_copy_taken(e, c) for c in used)


def _copy_taken(e: dict[str, Any], copy: tuple[str, int]) -> tuple[str, ...]:
    return ("shared copy", str(e["org"]), str(e["namespace"]), copy[0], str(copy[1]))


async def _call_takes(run: _Apply, e: dict[str, Any], held: dict[str, Any]) -> None:
    """For the dry run, of a redaction call of the entry's version the copy holds: the
    typed records it would delete (`curation._purge_kind_records`) and the shared copies
    of those the record names that it would take, taken, so a later entry of the key
    counts them no more than the apply finds them. As the call does: the records the
    copy's history ties to the version and the copies on its key it scrubs, under the head
    it leaves, less those the store's redaction kept (`_tied_records`)."""
    import server.memory.store as memory_repo
    from server.memory.app.curation import carried_shared_taken
    from server.memory.domain.redaction_lineage import later_copies

    key, home, version = _entry_key(e), _home_key(e), int(e["version"])
    heads = await memory_repo.memory_rows_by_identity_keys(list({key, home}), ch=run.ch)
    copy_head = heads.get(key)
    head = None if held["head"] or copy_head is None or copy_head.redacted_at else copy_head
    if carried := _shared_left(run, e):
        taken = await carried_shared_taken(key, str(e["sha"]), head, carried)
        _take_shared(run, taken, e)
    if not (schemas := list(e.get("record_schemas") or [])):
        return
    records = await memory_repo.kind_records(home, schemas, ch=run.ch)
    if not records:
        return
    history = await memory_repo.key_versions(home, [str(e["memory_id"])], ch=run.ch)
    if home != key:  # the call scrubs no row under the target's name, whose head it reads
        head = heads.get(home)
        head = None if head is None or head.redacted_at else head
    live = head.version if head is not None else None
    ordered = sorted((v for v in history if v.version >= version), key=lambda v: v.version)
    redacted = [version, *later_copies(ordered, version, live=live)]
    kept = set(e["head_records"])
    tied = _tied_records(e, history, redacted, records, live=live)
    run.taken.update(("record", *home, r) for r in tied if r not in kept)


async def _absent_records(run: _Apply, e: dict[str, Any]) -> bool:
    """The typed records the copy holds of a version it lacks that the version's redaction
    deleted, deleted, or in a dry run counted: whether there were any. A backup that copied
    the memory tables before the version was written and the record tables after holds a
    record its own history cannot tie to the version, which `_tied_records` ties by the
    key's history in the store the record carries (`_key_carries`), less those the
    store holds (`head_records`). A record an earlier entry of this run took, or would
    have, is not counted again."""
    import server.memory.store as memory_repo

    schemas = list(e.get("record_schemas") or [])
    home = _home_key(e)
    if not schemas or not (history := run.histories.get(home)):
        return False
    records = await memory_repo.kind_records(home, schemas, ch=run.ch)
    tied = _tied_records(e, history, [int(e["version"])], records, live=None)
    kept = set(e["head_records"])
    ids = [r for r in tied if r not in kept and ("record", *home, r) not in run.taken]
    run.taken.update(("record", *home, r) for r in ids)
    if ids and run.apply:
        await _purge_records(run, home, ids, schemas)
    return bool(ids)


async def _purge_records(
    run: _Apply, key: IdentityKey, ids: list[str], schemas: Sequence[str]
) -> None:
    """The typed records `ids` of the key, under its namespace's target, deleted from every
    record table, and the namespace's record mark moved: a delete moves none, and a record
    read answered before the purge is not reused."""
    import server.memory.store as memory_repo
    from server.core import namespace_write_marks

    org, namespace = key[0], key[1]
    await memory_repo.purge_kind_records(org, namespace, key[5], ids, schemas, ch=run.ch)
    await namespace_write_marks.bump(org, namespace, "record", ch=run.ch)


def _entry_key(e: dict[str, Any]) -> IdentityKey:
    """A redaction entry's key, as the export reads it off the version (`_record_key`)."""
    return (
        str(e["org"]),
        str(e["namespace"]),
        str(e["agent"]),
        str(e["user_id"]),
        str(e["session_id"]),
        str(e["memory_key"]),
    )


def _taken_by(e: dict[str, Any]) -> tuple[tuple[str, ...], ...]:
    """What a redaction of the entry's version takes by its key or its text, each by what
    selects it: the key's search, chunk and code-link rows, the shared copies promoted from
    the key that hold the text, the suggestions bound to the text and the facts stated
    beside it."""
    key, sha = _entry_key(e), str(e["sha"])
    suggestions = ("suggestions", *key, str(e["memory_id"]), sha)
    return ("derived", *key), ("shared", *key, sha), suggestions, ("operands", *key, sha)


async def _key_caches(run: _Apply, org: str, memory_key: str, *, count: bool = False) -> bool:
    """The cached answers and precedents of `memory_key` deleted, as `memory.redact`
    deletes them, or in a dry run, or with `count`, counted: whether there were any. False
    for a key an earlier entry of this run cleared, or would have, its redaction call
    included. The apply deleted with such a key every row that also names it; the dry run
    counted them there, and leaves them out here. A `count` of the apply's names the key
    cleared for no later entry: the delete that follows does."""
    import server.memory.store as memory_repo

    if (org, memory_key) in run.cleared_keys:
        return False
    besides = [] if run.apply else sorted(k for o, k in run.cleared_keys if o == org)
    deletes = (
        memory_repo.delete_llm_response_cache_by_key,
        memory_repo.delete_code_answers_by_key,
        memory_repo.delete_ask_precedents_by_key,
    )
    apply = run.apply and not count
    found = [
        await delete(org, memory_key, namespace=None, apply=apply, besides=besides, ch=run.ch)
        for delete in deletes
    ]
    if apply or not run.apply:
        run.cleared_keys.add((org, memory_key))
    return any(found)


def _target_key(org: str, target: HistoryTarget) -> IdentityKey:
    return (
        org,
        target.namespace,
        target.agent,
        target.user_id,
        target.session_id,
        target.memory_key,
    )


async def _records_dropped(run: _Apply, e: dict[str, Any], target: HistoryTarget) -> list[str]:
    """The typed records the copy holds of the entry's version, `target`, written with it
    or stating its text (`_tied_records`, the version taken for a redacted one, not the
    live head), that the store's redaction did not keep (`head_records`): it deleted
    them. One a pin copied forward with the store's head is the head's, which the store
    keeps."""
    import server.memory.store as memory_repo
    from server.memory.app.curation import record_schemas

    if not (schemas := record_schemas(target)):
        return []
    home = _home_key(e)
    records = await memory_repo.kind_records(home, schemas, ch=run.ch)
    if not records:
        return []
    history = await memory_repo.key_versions(home, [str(e["memory_id"])], ch=run.ch)
    kept = set(e["head_records"])
    tied = _tied_records(e, history, [int(e["version"])], records, live=None)
    return [r for r in tied if r not in kept]


def _scrub_again(run: _Apply, e: dict[str, Any], held: dict[str, Any]) -> bool:
    """Whether a version the copy holds marked is scrubbed again, as a retry of
    `memory.redact` is: its redaction may have stopped before its derived rows (it ended
    after the backup started, by the store's audit row or else by its time, or an earlier
    apply's call failed), and no apply's has ended it."""
    if held["redacted_at"] is None or held["done"]:
        return False
    ended = datetime.fromisoformat(e["ended_at"] or e["at"])
    return ended >= run.since or as_aware_utc(held["redacted_at"]) > run.exported


def _call(e: dict[str, Any]) -> tuple[str, str, str, str]:
    """A redaction call, as the copies on its key it scrubs under its time share it."""
    return (str(e["org"]), str(e["memory_id"]), str(e["at"]), str(e["sha"]))


def _listed_as_copy(run: _Apply, e: dict[str, Any], held: dict[str, Any]) -> bool:
    """For the dry run: a copy, below the live head, of an earlier entry's version whose
    call would scrub it, told by a real hash (a placeholder is every text's). A copy under
    a placeholder, and a profile version a redaction of another memory marks, are listed
    as the apply would issue them: it finds them marked and writes their rows."""
    from server.memory.domain.redaction_lineage import is_content_hash

    return not held["head"] and is_content_hash(str(e["sha"])) and _call(e) in run.redactions


async def _scrubbed_with_earlier(run: _Apply, e: dict[str, Any]) -> str:
    """A version an earlier entry's call in this run marked, a copy on its key or a
    profile version built from its memory: its row ends it, as a call's own does. A call
    that failed once it marked is run again for its own entry, which reaches the rows it
    marked again."""
    await _redacted(run, e)
    return SCRUBBED_WITH


async def _redacted(run: _Apply, e: dict[str, Any], shared: Sequence[Sequence[Any]] = ()) -> None:
    """The `memory.redact` row of the entry's version. Strict: the row says the
    redaction ended, and a second apply trusts it. With the `shared` copies the record
    carried for its key, and the key they were promoted from, which an export of the copy
    reads (`_APPLY_SHARED`): a backup that copied the shared tables before the promotion
    holds no row of them, and the version's own history row names none. And when the
    record's last redaction of the key ended (`asked_through`), which bounds the change
    requests the apply deleted: an export of the copy dates the entry by the row, and
    reads that time from it (`_REDACTION_ENDS`, `_KEPT_HEADS`). Labelled as the copy's row
    of the version, or as the store's when the copy lacks it or holds it with no label. The
    audit log keeps the row for its retention, forever by default."""
    from server.memory.api.models_crud import MemoryRedactInput
    from server.memory.domain.promotion_source import promotion_source

    reason, by = _attribution(e, run.actors)
    where = {c: e[c] for c in ("org", "memory_id", "version")}
    input_obj = MemoryRedactInput(**where, reason=reason, redacted_by=by)
    more: dict[str, Any] = {"asked_through": _when(run.asked_through[_home_key(e)])}
    if shared:
        source = promotion_source(*_entry_key(e))
        more |= {
            "shared_source": source,
            "shared": [[str(k), int(v), int(n)] for k, v, n in shared],
        }
    org, namespace = str(e["org"]), str(e["namespace"])
    at = (org, str(e["memory_id"]), int(e["version"]))
    row = run.labels.get(at) or e.get("label") or {}
    await _audit("memory.redact", org, namespace, input_obj, strict=True, more=more, row=row)


def _attribution(
    e: dict[str, Any], actors: dict[tuple[str, ...], str] | None = None
) -> tuple[str, str]:
    """The reason and actor of the entry's redaction. The version's mark holds them cut and
    joined, `reason|actor`, and either may hold the separator: the actor the `memory.redact`
    row that ended the mark names (`_REDACTION_ENDS`) ends it, or, for a version the call
    marked beside the one its row names (a profile's), that row's actor as `actors` holds
    it by the org, the namespace and the mark's time and text. A mark with neither, of a
    call whose row the audit log no longer holds, is split at its one separator; of more,
    the actor is not known: the mark is the reason, whole, and the actor is left empty.
    They name the apply's own row:
    the version's mark is the store's as it is (`reason_mark`)."""
    from server.memory.app.curation import REDACTED_BY_MAX

    mark = str(e["redaction_reason"])
    by = e.get("redacted_by")
    if by is None and actors:
        by = actors.get((str(e["org"]), str(e["namespace"]), str(e["at"]), mark))
    if by is not None:
        joined = "|" + str(by)[:REDACTED_BY_MAX]
        if mark.endswith(joined):
            return mark[: -len(joined)], str(by)
    if mark.count("|") == 1:
        reason, _, actor = mark.partition("|")
        return reason, actor
    return mark, ""


def _fingerprint_rows(e: dict[str, Any]) -> list[dict[str, Any]]:
    """A refusal entry's rows, as the removal wrote them."""
    at = _naive(e["at"])
    return [
        {**{c: e[c] for c in _GROUP}, "kind": k, "units": int(u), "digest": d, "created_at": at}
        for k, u, d in e["fingerprints"]
    ]


def _fingerprint_key(row: dict[str, Any]) -> tuple[str, ...]:
    return tuple(str(row[c]) for c in _FINGERPRINT_KEY)


async def _held_fingerprints(run: _Apply, entries: list[dict[str, Any]]) -> list[Any]:
    """The fingerprints the copy holds, of each entry's org (`_HELD_FINGERPRINTS`)."""
    from server.core.repo_base import query_all_sliced

    held: dict[str, set[tuple[str, ...]]] = {}
    for org, part in _by_org(entries):
        keys = sorted({_fingerprint_key(r) for e in part for r in _fingerprint_rows(e)})
        params = {"org": org, "keys": [(*k[:6], int(k[6]), k[7]) for k in keys]}
        rows = await query_all_sliced(run.ch, _HELD_FINGERPRINTS, params, "keys")
        held[org] = {_fingerprint_key(r) for r in rows}
    return [held[str(e["org"])] for e in entries]


async def _refusal_rows(run: _Apply, e: dict[str, Any], held: Any) -> str:
    """The entry's fingerprint rows the copy does not hold, as the removal wrote them."""
    from server.memory.store import refusals

    org = str(e["org"])
    missing = [
        r
        for r in _fingerprint_rows(e)
        if (k := _fingerprint_key(r)) not in held and (org, k) not in run.fingerprints
    ]
    if not missing:
        return "skipped: the copy holds it"
    if run.apply:
        await refusals.insert_clickhouse(run.ch, missing)
    run.fingerprints.update((org, _fingerprint_key(r)) for r in missing)  # a later entry's
    return ISSUED if run.apply else WOULD


async def _held_patterns(run: _Apply, entries: list[dict[str, Any]]) -> list[Any]:
    """Whether the copy holds a row of each entry's pattern id, live or removed."""
    from server.core.ch_params import chunks

    held: set[str] = set()
    for part in chunks(sorted({str(e["pattern_id"]) for e in entries})):
        rows = await run.ch.query_all(_COPY_PATTERNS, params={"ids": part})
        held.update(str(r["pid"]) for r in rows)
    return [str(e["pattern_id"]) in held for e in entries]


async def _blacklist(run: _Apply, e: dict[str, Any], held: Any) -> str:
    """`blacklist.add` of the pattern under its id and author, without a sweep."""
    from server.memory.api.models_blacklist import BlacklistAddInput
    from server.memory.app import blacklist
    from server.memory.domain.provenance import pipeline_actor

    if held:
        return "skipped: the copy holds it"
    if not run.apply:
        return WOULD
    fields = ("org", "namespace", "pattern", "pattern_type", "scope", "reason", "created_by")
    input_obj = BlacklistAddInput(**{c: e[c] for c in fields})
    # The author the row records: the CLI's actor would outrank the body's.
    with pipeline_actor(str(e["created_by"])):
        await blacklist.add(input_obj, str(e["pattern_id"]))
    # Under the scope the pattern reaches, as a cell administrator's global add is: a
    # global pattern is stored under org `*`, an org pattern under namespace `*`.
    org, namespace = ("-" if str(e[c]) == "*" else str(e[c]) for c in ("org", "namespace"))
    await _audit("blacklist.add", org, namespace, input_obj)
    return ISSUED


async def _erasure(run: _Apply, e: dict[str, Any], _held: Any) -> str:
    """The erasure run again under its own id and request time. It skips the steps the
    copy's ledger shows done in a row checkpointed before the point less the clocks' skew
    (`_trusted_before`) or written by an earlier apply of this record
    (`ledger.trusted_row`), and no others: a table the backup
    copied before it reached the ledger may lack a later step's deletes. A session saga's
    run skips none: it fences no write, so the turns written after a step ran are in the
    copy, and its last run deleted them. The copy's ledger row then reads completed, with
    a census of the copy. A copy from after that run's census, which found the session
    empty, holds its deletes and the turns written since, which it kept: no step runs,
    and its receipt and completed row are written (`saga.complete_session_carried`). A
    completed row of a session saga from before the point stands only for its last run
    (`_last_run_in_copy`). When that run, from its start to its census, overlaps the
    backup, from the clocks' skew before the point to that after its end, the copy's rows
    of the session may be turns that run deleted or turns written since, and no clock
    tells which: a copy that holds any is not carried, and no step runs
    (`_run_in_backup`).
    So too for a census before the point whose checkpoint of every step the copy's ledger
    lacks (`_ledger_unproven`). One that holds none runs every step, which finds nothing
    to delete, and writes the apply's receipt, which closes a start of the saga the backup
    copied. Every other saga but a speaker's fences its scope's writes while it runs, and
    its scope may write again once it completed: one that first completed before the
    backup's end and the skew (the record's `first_at`: a later run the ledger keeps alone
    may have run only the steps a failed row it listed lacked) may find those writes, which
    the store kept, in a copy that holds rows of its scope, or in the rows no census counts
    (a grant, a group membership) that a step left to run changes, and no time in every
    table tells them from the rows it removed. It is not carried, and no step runs
    (`_held_since`). A speaker's saga fences
    none, so one requested before then is not carried in such a copy either. Nor is one
    whose completed row in the copy is an earlier run's, in any copy (`_last_run_in_copy`):
    its later run ran again the steps the failed row it resumed from lacked, which the copy
    does not show, and a step may reach rows no census counts. Nor, dry run included, is a
    user's where the copy's directory ties to the user other spellings than the store's did
    when the saga pinned them, or counts other addresses among them as the user's
    (`_spelling_gaps`): its steps and its census read them from that directory, so its run
    would leave the rows under one the copy does not tie, and count none of them, and would
    delete the rows under one only the copy ties, which the store kept. One whose record
    pins none is not carried either: nothing tells whether both tie the same
    (`_ties_unknown`)."""
    from server.erasure.app.saga import (
        audit_namespace,
        complete_session_carried,
        record_erasure_again,
        restore_carry_apply,
    )
    from server.erasure.domain.owner_notices import without_notices
    from server.erasure.store.ledger import trusted_row

    org, erasure_id = str(e["org"]), str(e["id"])
    trusted = await trusted_row(
        org, erasure_id, before=_trusted_before(run, e), actor=run.actor, ch=run.ch
    )
    completed = trusted is not None and trusted["status"] == "completed"
    during = _run_in_backup(run, e)
    if trusted is not None and completed and _last_run_in_copy(run, e, trusted):
        return "skipped: completed in the copy"
    # The live ledger leaves out a request older than its window, an apply's rows too.
    applied = {"id": erasure_id, "org": org, "actor": run.actor}
    if await run.ch.query_one(_APPLY_COMPLETED, params=applied):
        return "skipped: completed in the copy by an earlier apply"
    census = _census_before_point(run, e)
    unproven = census is not None and _ledger_unproven(e, trusted)
    if (during or unproven) and (rows := await _session_rows(run, e)):
        run.not_carried.add(erasure_id)
        if during:
            when = (
                "its last run, from its start, or its request when the file names none, to "
                "its last census, or its time in the file when it names none, overlaps the "
                "time the backup may have run, from the clocks' skew before the point to "
                "that after the backup's end (--backup-end),"
            )
        else:
            when = (
                "its last census is before the point, the copy's ledger holds no checkpoint "
                "of it from before the point naming every step, which a copy from before the "
                "census lacks (check --point against the backup's start) and so does one "
                "whose ledger a merge left with a later row of the saga alone,"
            )
        return (
            f"not carried: {when} and the copy holds {rows} rows of the session, which the "
            "backup may have copied before that run deleted them or which were written "
            "since: no step runs; send `erasure.request` again for the session its line in "
            "the record names, which deletes them all" + await _resumed(run, erasure_id)
        )
    # The copy's completed row is an earlier run's (`_last_run_in_copy`): its steps may
    # reach rows no census counts, a grant made since among them.
    if completed and e["scope_type"] != "session":
        run.not_carried.add(erasure_id)
        why = _held_by_earlier_run()
        return (
            _scope_not_carried(e, why)
            + await _resumed(run, erasure_id)
            + await _repinned(e)
            + await _respelled(run.ch, e)
        )
    # Its run and its census here read the user's spellings from the copy's directory.
    if _ties_unknown(e):
        run.not_carried.add(erasure_id)
        return (
            f"not carried: {_TIES_UNKNOWN}: no step runs; {_COMPARE_TIES}, then send "
            "`erasure.request` again for the scope its line in the record names, which deletes "
            "every row of it the copy holds" + await _resumed(run, erasure_id) + await _repinned(e)
        )
    if any(gaps := await _spelling_gaps(run.ch, e)):
        run.respelled.add(erasure_id)
        return (
            f"not carried: {_spellings_differ(gaps)}: no step runs{_tie_first(gaps)}"
            + await _resumed(run, erasure_id)
            + await _repinned(e)
        )
    # A session saga runs every step again.
    done = set(trusted["done"]) if trusted is not None and e["scope_type"] != "session" else set()
    # A speaker's saga fences no write (`scopes.may_cover_intake`): from its request on.
    # Any other from its first completion: a later run may have run only some steps again.
    speaker = e["scope_type"] == "speaker"
    if (
        e["scope_type"] != "session"
        and _before_backup_end(run, _at(e["requested_at" if speaker else "first_at"]))
        and (why := await _held_since(run, e, done))
    ):
        run.not_carried.add(erasure_id)
        return _scope_not_carried(e, why) + await _resumed(run, erasure_id) + await _repinned(e)
    verified_at = None if unproven else census
    if not run.apply:
        if verified_at is not None:
            return f"{WOULD}, {_UNRUN}"
        steps = f" ({len(done)} steps done in the copy)" if done else ""
        return f"{WOULD}{steps}"
    # The counts and times the done steps saved: a speaker saga's step done does not run.
    # Not the notices to source owners it had still to send, which the store sent since:
    # the copy's recovery pass would send each again.
    detail = without_notices(str(trusted["detail"])) if done and trusted is not None else ""
    input_obj, row = _ledger_row(e, run.actor, detail=detail)
    namespace = audit_namespace(input_obj.scope_type, input_obj.scope_value)
    # A backup from before the request holds no governance record of it, which its steps
    # write under (`journalled_by`): written first, a refused one fails the entry.
    await record_erasure_again(input_obj, erasure_id, run.actor)
    if verified_at is not None:
        with restore_carry_apply():
            await complete_session_carried(input_obj, row, erasure_id, to_naive_utc(verified_at))
        await _audit("erasure.request", org, namespace, input_obj)
        return f"{ISSUED}, {_UNRUN}"
    out = await _rerun(input_obj, row, done)
    await _audit("erasure.request", org, namespace, input_obj)
    if out.status != "completed":
        return f"failed: the saga ended {out.status}: {out.failure_reason[:160]}"
    return f"{ISSUED}, residue {out.residue_count}"


def _scope_not_carried(e: dict[str, Any], why: str) -> str:
    """The line of an erasure other than a session's that is not carried, for `why`, and
    what to send again (`_PREVIEW_AGAIN` for a speaker's)."""
    again = (
        _PREVIEW_AGAIN
        if e["scope_type"] == "speaker"
        else "send `erasure.request` again for the scope its line in the record names"
    )
    return f"not carried: {why}: no step runs; {again}: that request deletes them all"


def _held_by_earlier_run() -> str:
    """Why an erasure whose completed row in the copy is an earlier run's is not carried:
    its later run, the recovery worker's of a failed row it listed, ran again only the
    steps that row lacked, which the copy shows none of, and a step may reach rows no
    census counts."""
    return (
        "the copy holds the completed row of an earlier run of it, and the record names a "
        "later run, which ran again only the steps the failed row it resumed from lacked "
        "and which the copy shows none of, so the copy's rows of its scope, and those no "
        "census counts, may be ones that run deleted or ones the store kept"
    )


async def _held_since(run: _Apply, e: dict[str, Any], done: set[str]) -> str:
    """Why erasure `e`, which first completed before the backup's end and the clocks' skew
    (a speaker's: was requested), is not carried in the copy, or '' when its run there
    changes no row written since: the copy holds rows of its scope, or a step it would
    run changes rows no census counts (`census.STEP_ONLY_TABLES`, such as a grant), the
    steps `done` in the copy aside, and a table the backup copied after the erasure may
    hold such rows its scope wrote since. The steps are those its run here takes, the
    ClickHouse authority's. A step whose entry names no table is left out: what it
    changes follows from rows a census counts, which the copy holds none of here, as
    `entity_names.prune` reaches only the user's own names and `kinds.recompute` only the
    hypotheses the user's experiments assessed; or was written before the request, as
    `label_reached.erase` deletes only rows labelled with an erased name's earlier life."""
    from server.erasure.app.saga_steps import authority_steps, steps_for
    from server.erasure.store.census import STEP_ONLY_TABLES

    if rows := await _scope_rows(run, e):
        return (
            f"{_since_backup(e)}, and the copy holds {rows} rows of its scope, which no time "
            "in them tells from those it deleted"
        )
    steps = authority_steps(steps_for(str(e["scope_type"])))
    left = {name for name, _ in steps} - done - _not_restored()
    if not (uncounted := sorted(name for name in left if STEP_ONLY_TABLES.get(name))):
        return ""
    return (
        f"{_since_backup(e)}, and the steps it would run, {', '.join(uncounted)}, change rows "
        "no census counts, so the copy's may be ones it removed or ones written since"
    )


def _since_backup(e: dict[str, Any]) -> str:
    """Why an erasure that completed, or for a speaker's was requested, before the backup's
    end may find what its scope wrote since in the copy: the opening of its not-carried
    line (`_held_since`)."""
    when = (
        "a speaker's erasure fences no write, and it was requested"
        if e["scope_type"] == "speaker"
        else "it first completed"
    )
    return (
        f"{when} before the backup's end and the clocks' skew after it (--backup-end), so a "
        "table the backup copied after it ran may hold what its scope wrote since, which the "
        "store kept"
    )


async def _repinned(e: dict[str, Any]) -> str:
    """What a not-carried user erasure adds to its line when the copy's directory ties to
    the user as verified none of some emails its saga keyed the person's records by (the
    record's `person_hashes`), as one verified after the backup: a run in the copy, an
    `erasure.request` sent again or the recovery worker's of a row that pins none, keys
    them by those the copy ties, and misses the others' records. '' when it ties them
    all, or the record pins none. Person hashes are compared, which need no entity key."""
    from server.erasure.app.saga_steps import verified_person_hashes

    if e["scope_type"] != "user_id" or not (pinned := e.get("person_hashes")):
        return ""
    held = await verified_person_hashes(str(e["org"]), str(e["scope_value"]))
    if not (missing := len(set(pinned) - set(held))):
        return ""
    return (
        "; its saga keyed the user's person records by verified emails the copy's "
        f"directory does not tie to the user ({missing}), which a run in the copy misses: "
        "verify them for the user again before it runs"
    )


# What a user saga pins of the names its steps read from the directory, in the order of
# `saga_steps.SpellingPins`.
_SPELLING_PINS: Final = ("spelling_hashes", "address_hashes", "naming_hashes")


class _Gaps(NamedTuple):
    """How a user erasure's spellings of the user differ between its saga's and the copy's
    directory: how many its saga pinned that the copy does not tie to the user (`missing`),
    and how many the copy ties that its saga did not pin (`extra`). And of those both tie,
    the addresses at which the copy holds another person's email alias: how many only the
    store's directory counted as the user's (`unverified` here), and how many only the
    copy's does (`verified`)."""

    missing: int = 0
    extra: int = 0
    unverified: int = 0
    verified: int = 0


async def _spelling_gaps(ch: Any, e: dict[str, Any]) -> _Gaps:
    """How the spellings the saga of user erasure `e` pinned (the record's
    `spelling_hashes`), every one the user's account alone held in the store's directory when
    it first ran, and those that named the user in an entry another caller typed (its
    `naming_hashes`, a verified alias's address among them), differ from those of the copy's
    directory: an email verified for the user after the backup is missing here, and one that
    stopped being the account's since, whose rows the store kept, is extra. The alias steps
    also take another person's alias at an address among the first, of those the claim check
    counts as the user's (the record's `address_hashes`): a user id that became an
    account's since the backup is a spelling in both and such an address in the store alone.
    It counts only where the copy holds an alias at it for the step to delete or leave. Each
    is hashed as the saga hashed its own (`saga_steps.spelling_pins`), which needs no key.
    None for another scope, and for a line that pins none (`_ties_unknown`)."""
    from server.erasure.app.saga_steps import folded_spellings, form_hashes, spelling_pins

    pins = [e.get(pin) for pin in _SPELLING_PINS]
    if e["scope_type"] != "user_id" or None in pins:
        return _Gaps()
    org, user_id = str(e["org"]), str(e["scope_value"])
    spelled, addressed, naming = (set(p or []) for p in pins)
    tied, held, named = map(set, await spelling_pins(org, user_id))
    apart = (addressed ^ held) & spelled & tied
    if apart:
        params = {"org": org, "spellings": await folded_spellings(org, user_id)}
        rows = await ch.query_all(_OTHERS_ALIASES, params=params)
        apart &= set(form_hashes(org, (str(r["address"]) for r in rows)))
    return _Gaps(
        len((spelled - tied) | (naming - named)),
        len((tied - spelled) | (named - naming)),
        len(apart & addressed),
        len(apart & held),
    )


def _spellings_differ(gaps: _Gaps) -> str:
    """Why a user erasure is not carried in a copy whose directory ties to the user other
    spellings than its saga pinned (`_spelling_gaps`). It counts them and names none."""
    why = []
    if gaps.missing:
        why.append(
            f"the copy's directory does not tie to the user {gaps.missing} of the spellings "
            "its saga found the user's rows under (the record's `spelling_hashes` and "
            "`naming_hashes`), so its run here would not reach what it deleted under them, nor "
            "would its census count it"
        )
    if gaps.extra:
        why.append(
            "the copy's directory ties to the user spellings the store's did not when its saga "
            f"ran ({gaps.extra}, not among the record's `spelling_hashes` or "
            "`naming_hashes`), so its run here would delete the rows under them too, which the "
            "store kept"
        )
    if gaps.unverified:
        why.append(
            f"the copy's directory does not hold {gaps.unverified} of the user's addresses "
            "verified as the store's did when its saga ran (the record's `address_hashes`), so "
            "its run here would leave the email aliases of others that it deleted at them"
        )
    if gaps.verified:
        why.append(
            "the copy's directory holds addresses of the user verified that the store's did "
            f"not when its saga ran ({gaps.verified}, not among the record's "
            "`address_hashes`), so its run here would delete the email aliases of others at "
            "them, which the store kept"
        )
    return ", and ".join(why)


def _to_tie(gaps: _Gaps) -> str:
    """What makes the copy's directory tie the spellings the erasure's saga pinned, by
    the guide's steps (`SPELLINGS_DOC`)."""
    steps = []
    if gaps.missing:
        steps.append("tie the missing ones to the user again")
    if gaps.extra:
        steps.append("untie the extra ones from the user as the store did")
    if gaps.unverified:
        steps.append("verify the addresses only the store held verified")
    if gaps.verified:
        steps.append("end the verification of those only the copy holds verified")
    return f"{' and '.join(steps)} ({SPELLINGS_DOC})"


def _tie_first(gaps: _Gaps) -> str:
    """What a line not carried for `gaps` adds: the copy's directory is put right with
    every process still stopped, once the apply carried what it could by the directory as
    it is (another erasure of the user may pin those spellings, and a link refuses while a
    grant the apply revokes is live), and the apply run again, whose check holds until the
    spellings are the same. A request sent instead has no such check."""
    return (
        "; once the apply ran with `--apply`, and with every server and worker still "
        f"stopped, {_to_tie(gaps)}, then run the apply again, which checks it again; an "
        "`erasure.request` sent before deletes by the spellings the copy's directory ties "
        "when it runs"
    )


# Why a user erasure whose record pins no spellings is not carried, and what to do first
# (`_ties_unknown`).
_TIES_UNKNOWN = (
    "the record pins none of the spellings its saga found the user's rows under, so nothing "
    "tells whether the copy's directory ties the same"
)
_COMPARE_TIES = (
    "compare the user's accounts in the copy with the store's when it ran, and put them "
    f"right ({SPELLINGS_DOC})"
)


def _ties_unknown(e: dict[str, Any]) -> bool:
    """Whether the record of user erasure `e` pins none of the spellings its saga found the
    user's rows under, as an older build's, or one that build began and this one resumed
    past the step that unties them: a run in the copy reads them from its directory, and
    where that ties the user id alone the store's may have tied an email too. A principal
    that has one spelling (`principals.has_aliases`) is found under it in both."""
    from server.core.principals import has_aliases

    return (
        e["scope_type"] == "user_id"
        and None in (e.get(pin) for pin in _SPELLING_PINS)
        and has_aliases(str(e["scope_value"]))
    )


async def _respelled(ch: Any, e: dict[str, Any]) -> str:
    """What a user erasure not carried for another reason adds to its line when the copy's
    directory ties to the user other spellings than its saga pinned (`_spelling_gaps`), or
    nothing tells whether it does (`_ties_unknown`): a run in the copy, an
    `erasure.request` sent again or the recovery worker's, reads the copy's directory,
    misses the rows under one it does not tie and deletes those under one only it ties. ''
    when they are the same. The line counts them and names none."""
    if _ties_unknown(e):
        return f"; {_TIES_UNKNOWN}: {_COMPARE_TIES} before it runs"
    if not any(gaps := await _spelling_gaps(ch, e)):
        return ""
    why = []
    if gaps.missing:
        why.append(
            "its saga found the user's rows under spellings the copy's directory does not tie "
            f"to the user ({gaps.missing}), which a run in the copy misses"
        )
    if gaps.extra:
        why.append(
            "the copy's directory ties to the user spellings the store's did not when its saga "
            f"ran ({gaps.extra}), whose rows a run in the copy deletes too"
        )
    if gaps.unverified:
        why.append(
            "its saga deleted the email aliases of others at addresses of the user the copy's "
            f"directory does not hold verified ({gaps.unverified}), which a run in the copy "
            "leaves"
        )
    if gaps.verified:
        why.append(
            "the copy's directory holds addresses of the user verified that the store's did "
            f"not when its saga ran ({gaps.verified}), and a run in the copy deletes the email "
            "aliases of others at them too"
        )
    return f"; {', and '.join(why)}: {_to_tie(gaps)} before it runs"


async def _resumed(run: _Apply, erasure_id: str) -> str:
    """What a not-carried erasure the copy's ledger holds as one that will run
    (`ledger.WILL_RUN`, in its live window) adds to its line: the recovery worker of a
    server started on the copy may run it again, unless it abandons it for its attempts
    first, which deletes them as well; '' when it does not."""
    from server.erasure.domain.failure_reason import (
        ABANDONED_REASON_PREFIX,
        REPLAY_PENDING_REASON,
    )
    from server.erasure.store.ledger import LIVE_LEDGER, WILL_RUN

    held = await run.ch.query_one(
        "SELECT 1 AS hit FROM loom.erasure_requests FINAL WHERE id = {id:UUID} AND "
        f"{LIVE_LEDGER} AND {WILL_RUN} LIMIT 1",
        params={
            "id": erasure_id,
            "abandoned": ABANDONED_REASON_PREFIX,
            "pending": REPLAY_PENDING_REASON,
        },
    )
    if held is None:
        return ""
    return (
        "; the copy's ledger holds it unfinished, and the recovery worker of a server "
        "started on the copy may run it again, which deletes them too"
    )


def _trusted_before(run: _Apply, e: dict[str, Any]) -> datetime:
    """The time before which a checkpoint of erasure `e` in the copy's ledger is trusted
    (`ledger.trusted_row`). A step's checkpoint is stamped on its process's clock, which
    may lag the backup's by the clocks' skew, so one that landed while the backup ran can
    read up to that much before the point: every saga's but a session's is trusted only
    before the point less the skew. One that completed while the backup ran is then not
    trusted, and runs again past the steps trusted only in a copy that holds no row of its
    scope, and only when those steps include each one left that changes a table no census
    counts (`_held_since`). A session saga runs every step again whatever its checkpoints
    show done, and its census, read with the skew, tells whether the copy holds its deletes
    (`_census_before_point`, `_last_run_in_copy`)."""
    if e["scope_type"] == "session":
        return run.point
    return run.point - clock_skew()


def _census_before_point(run: _Apply, e: dict[str, Any]) -> datetime | None:
    """The latest time a census of session erasure `e` found the session empty, when it
    is before the point less the clocks' skew: the copy then holds what its runs deleted,
    and no step of it need run there, unless its ledger says otherwise
    (`_ledger_unproven`); else None. The census saw its deletes land, so no write bound
    applies, only the clocks' skew: its time is on its process's clock, the point on the
    backup's, read to the second as `trusted_row` reads it."""
    if e["scope_type"] != "session" or not e.get("verified_at"):
        return None
    verified_at = datetime.fromisoformat(e["verified_at"])
    return verified_at if _before_point(run, verified_at) else None


def _ledger_unproven(e: dict[str, Any], trusted: dict[str, Any] | None) -> bool:
    """Whether the copy's ledger can hold the rows of session erasure `e`, 6 days from its
    request, and holds no checkpoint from before the point naming every step. Each step
    checkpoints before the census, so such a copy is from before the census, when the
    point is later than the backup's start, and holds the rows the steps deleted; or a
    merge kept only a later row of the saga, one in the point's second that neither the
    trusted read nor the later-checkpoint read names, and the copy holds the turns written
    since the census. No time tells which. Past the ledger's window the point alone
    decides."""
    from server.erasure.app.saga import SESSION_CARRIED_STEPS
    from server.erasure.domain.ledger_sql import SESSION_ROW_LIVE_DAYS

    window = datetime.now(UTC) - timedelta(days=SESSION_ROW_LIVE_DAYS)
    if datetime.fromisoformat(e["requested_at"]) <= window:
        return False
    return trusted is None or not SESSION_CARRIED_STEPS <= set(trusted["done"])


def _last_run_in_copy(run: _Apply, e: dict[str, Any], trusted: dict[str, Any]) -> bool:
    """Whether the copy holds what the last run of erasure `e` deleted, so that its
    completed row from before the point, `trusted`, stands for that run. The recovery
    worker can run a saga again that it listed failed before a resume completed it: that
    later run runs again the steps the listed row lacked, which delete what the scope
    wrote to their tables since the completion, as every saga but a session's fences its
    scope's writes only while it runs. The copy's row stands for the last run when it
    completed when the file names, both stamped to the second by that run's completed row,
    on that run's clock; else the copy shows none of that run's steps, and the erasure is
    not carried (`_scope_not_carried`). A session saga fences none, and the copy
    holds its last run's deletes when its last census is before the point less the clocks'
    skew. With no census time in the file (a receipt of it names none, or the audit log
    holds no receipt of a saga the ledger holds), the erasure's time there, which follows
    every census, stands for it."""
    if e["scope_type"] != "session":
        done_at = trusted["completed_at"]
        return done_at is not None and _at(done_at) == _at(e["at"]).replace(microsecond=0)
    return _before_point(run, _last_census(e))


def _after_backup(run: _Apply, at: datetime) -> bool:
    """Whether a checkpoint stamped at `at`, to the second, is later than any the backup
    could copy: the backup's end, which `--backup-end` names to the second, and the clocks'
    skew, as a process clock may lead the backup's."""
    return at > run.backup_end.replace(microsecond=0) + clock_skew()


def _run_in_backup(run: _Apply, e: dict[str, Any]) -> bool:
    """Whether the last run of session erasure `e` overlaps the time the backup may have
    run: from the clocks' skew before the point to that after the backup's end, each read
    to the second, which the backup's own time may follow by up to a second. The run
    deletes from its start (`_run_from`) on, and its census reads one table after another
    until its time: a turn written meanwhile behind a table it read stays. The backup
    copies its tables one after another too, so it may have copied the session's turns
    before that run deleted them or after, with a turn written since, and the ledger before
    or after the run. A completed row that matches the census proves only that it copied
    the ledger after the run; a turn written since may be in the copy, and the store kept
    it."""
    at = _last_census(e)
    return (
        e["scope_type"] == "session"
        and not _before_point(run, at)
        and _before_backup_end(run, min(_run_from(e), at))
    )


def _before_backup_end(run: _Apply, at: datetime) -> bool:
    """Whether `at`, a time on a process's clock, is before the backup's end and the
    clocks' skew after it, the end read to the second, which the backup's own time may
    follow by up to a second: a table the backup copied may have been read after it."""
    end = run.backup_end.replace(microsecond=0)
    return at < end + clock_skew() + timedelta(seconds=1)


def _run_from(e: dict[str, Any]) -> datetime:
    """From when the last run of session erasure `e` may have deleted: the latest start of
    a run its receipts name, each of which deleted from its start on, or its request's time
    in the file when none is held (an older build's receipt names no run, an apply's
    started none, and the audit log may have dropped a start)."""
    return datetime.fromisoformat(e.get("run_from") or e["requested_at"])


def _last_census(e: dict[str, Any]) -> datetime:
    """The last census of erasure `e` in the file, else its time there, which follows it."""
    return datetime.fromisoformat(e.get("verified_at") or e["at"])


async def _scope_rows(run: _Apply, e: dict[str, Any]) -> int:
    """The rows of erasure `e`'s scope the copy holds, as its census counts them: a
    namespace's with its mirrors, a user's under each of its spellings, the person keys
    of the hashes its saga pinned (`_ledger_row`) and its receipts to the second of its
    request (`recorded_scope`), as its run would count them."""
    from server.erasure.app import speaker_saga
    from server.erasure.app.saga_steps import (
        census_contact_keys,
        census_spellings,
        erased_scope,
        pinning_in,
    )
    from server.erasure.domain.scopes import parse_namespace_list
    from server.erasure.store.census import table_residue
    from server.erasure.store.mutations import recorded_scope

    org, kind, scope = str(e["org"]), str(e["scope_type"]), str(e["scope_value"])
    _, row = _ledger_row(e, run.actor, detail="")
    with recorded_scope(row["requested_at"]):
        if kind == "speaker":
            state = await speaker_saga.start_run(org, str(e["id"]), scope, row)
            return sum((await speaker_saga.speaker_residue(state)).values())
        names: str | list[str] = scope
        if kind == "namespace_list":
            kind, names = "namespace", parse_namespace_list(scope)
        spellings = await census_spellings(org, kind, names)
        with pinning_in(row):
            contact_keys = await census_contact_keys(org, kind, names)
        async with erased_scope(org, kind, names, ch=run.ch) as counted:
            counts = await table_residue(
                org, kind, counted, ch=run.ch, spellings=spellings, contact_keys=contact_keys
            )
    return sum(counts.values())


async def _session_rows(run: _Apply, e: dict[str, Any]) -> int:
    """The rows of session erasure `e`'s session the copy holds, as its census counts
    them: every table a step of the saga deletes from."""
    from server.erasure.store.census import table_residue

    residue = await table_residue(str(e["org"]), "session", str(e["scope_value"]), ch=run.ch)
    return sum(residue.values())


def _before_point(run: _Apply, at: datetime) -> bool:
    """Whether `at`, a time on a process's clock, is before the point less the clocks'
    skew, the point read to the second as `trusted_row` reads it."""
    return at < run.point.replace(microsecond=0) - clock_skew()


def _not_restored() -> set[str]:
    """The steps that reach past what a restore of ClickHouse or of Lite brings back: the
    external backends and a `loom authority migrate` pre-copy, where run again they would
    remove what the user sent there after the erasure, and the notices to the owners of the
    table and push sources, whom the store's run told."""
    from server.erasure.app.backends import all_backends
    from server.erasure.app.owner_notices import CAPTURE_STEP, NOTIFY_STEP
    from server.erasure.app.saga_steps import CH_AUTHORITY_STEPS

    verbs = ("delete_user", "delete_namespace")
    external = {f"{b.name}.{verb}" for b in all_backends() for verb in verbs}
    return {*CH_AUTHORITY_STEPS, *external, CAPTURE_STEP, NOTIFY_STEP}


def _ledger_row(e: dict[str, Any], actor: str, *, detail: str) -> tuple[Any, Any]:
    """The request of erasure `e` and the ledger row its run in the copy writes as
    `actor`, with the `detail` of the copy's trusted row it resumes from, '' for none,
    pinning the person hashes of a user's saga the record's line names (`person_hashes`,
    an empty list too): those of the emails the store's directory tied to the user as
    verified when the saga first ran, which the copy's older directory may not tie. A
    line that names none, an older build's saga, pins none, and the run reads the copy's
    directory. The line's `spelling_hashes` and `address_hashes` are pinned beside them as
    they are, so a record of the copy carries the store's; its steps read the spellings from
    the copy's directory, which `_spelling_gaps` found tying those and no other. A namespace
    erasure's row holds the reach plan the line names (`label_reach`), which its
    `label_reached.erase` step erases other namespaces' labelled rows by: without one the
    step erases nothing."""
    from server.erasure.app.label_reach import PLAN_KEY
    from server.erasure.app.saga import input_from_ledger_row, request_row_template
    from server.erasure.domain.receipts import pin_detail, with_key

    input_obj = input_from_ledger_row(e)
    requested = _naive(e["requested_at"])
    if input_obj.scope_type == "session":
        # Its rows leave the ledger 7 days after their request: written at the apply's
        # time, they tell a later apply of the record it ran (`_APPLY_COMPLETED`). Its
        # steps read no request time.
        requested = naive_utc_now()
    detail = pin_detail(
        e.get("person_hashes"),
        detail,
        spelling_hashes=e.get("spelling_hashes"),
        address_hashes=e.get("address_hashes"),
        naming_hashes=e.get("naming_hashes"),
    )
    if (plan := e.get(PLAN_KEY)) is not None:
        detail = with_key(detail, PLAN_KEY, plan)
    row = request_row_template(
        erasure_id=str(e["id"]),
        input=input_obj,
        actor=actor,
        requested_at=requested,
        attempts=1,
        mirror_marked=bool(e["mirror_marked"]),
        reference=str(e.get("reference") or ""),
        detail=detail,
    )
    return input_obj, row


async def _rerun(input_obj: Any, row: Any, done: set[str]) -> Any:
    """The saga of the request `input_obj` run past the steps `done` and those
    `_not_restored`, its ledger rows as `row`, its receipt the apply's own."""
    from server.erasure.app.saga import restore_carry_apply, run_saga, saga_session

    with restore_carry_apply():
        async with saga_session():
            return await run_saga(
                input=input_obj,
                row=row,
                erasure_id=str(row["id"]),
                requested_at=row["requested_at"],
                previously_completed=done | _not_restored(),
            )


async def _grant_heads(run: _Apply, entries: list[dict[str, Any]]) -> list[Any]:
    """The copy's grant head of each entry's (org, namespace, subject), or None."""
    from server.core import pg
    from server.core.ch_params import chunks

    if pg.enabled():  # Postgres holds the grants' head: the ClickHouse rows are frozen
        raise RuntimeError(f"loom restore-carry: {_UNDER_POSTGRES}")
    keys = [tuple(str(e[c]) for c in _GRANTEE) for e in entries]
    heads: dict[tuple[str, ...], Any] = {}
    for part in chunks(sorted(set(keys))):
        for r in await run.ch.query_all(_COPY_GRANTS, params={"keys": part}):
            heads[tuple(str(r[c]) for c in _GRANTEE)] = r
    return [heads.get(k) for k in keys]


async def _grant_revoke(run: _Apply, e: dict[str, Any], head: Any) -> str:
    """The grant the entry names ended where the copy holds it live from before the store's
    ended, by a revocation or by its expiry: the row stored under the entry's subject alone
    (`grants.revoke_stored_grant`). The record holds an entry for every row a `grants.revoke`
    took in the store, those of the account's other spellings, of the tokens it minted and
    of the repository's other branches, so the op, which finds them again by the copy's
    directory, would take a grant the store kept: the copy may still tie an account the
    store unlinked. A namespace whose only admin it is, or whose only one with no expiry,
    refuses it: a grant made after the backup is not in the copy. One past its expiry gives
    no access, so it is no live grant."""
    from server.core.errors import PreconditionFailedError
    from server.core.grant_sql import unended
    from server.identity.api.models_grants import GrantsRevokeInput
    from server.identity.app.grants import revoke_stored_grant

    who = {c: str(e[c]) for c in _GRANTEE}
    if head is None or not unended(head):
        return "skipped: no live grant in the copy"
    # The record carries only an ended head: a grant of the end's own second is it.
    if as_aware_utc(head["granted_at"]) > datetime.fromisoformat(e["at"]):
        return "skipped: granted again since that grant ended"
    if not run.apply:
        return WOULD
    input_obj = GrantsRevokeInput(
        org=who["org"], namespace=who["namespace"], subject=who["subject"]
    )
    try:
        ended = await revoke_stored_grant(input_obj)
    except PreconditionFailedError:  # its only refusal: the namespace's last lasting admin
        return (
            "failed: the copy holds no other admin of the namespace whose grant does not "
            "expire; grant one there (grants.create role=admin replace=true, with no "
            "expires_at), then run again"
        )
    if not ended:  # its expiry passed since the batch's read
        return "skipped: no live grant in the copy"
    await _audit("grants.revoke", who["org"], who["namespace"], input_obj)
    return ISSUED


@dataclass(frozen=True)
class _Step:
    """One kind of entry: `read` what the copy holds for a batch of them, then `carry`
    each, with what was read for it."""

    kind: str
    read: Callable[[_Apply, list[dict[str, Any]]], Awaitable[list[Any]]]
    carry: Callable[[_Apply, dict[str, Any], Any], Awaitable[str]]
    # Told of each entry that failed, its batch's read included.
    failed: Callable[[_Apply, dict[str, Any]], None] | None = None
    # Run once the step's entries are carried; returns how many of its writes failed.
    finish: Callable[[_Apply], Awaitable[int]] | None = None


# The kinds in the order apply issues them. Erasures first: a memory write waits for an
# unfinished erasure that may reach it, and the copy may hold one the record finishes.
# Then the tombstones, before the refusals: a tombstone is checked against the erasure
# refusals of its scope, which an erasure run here records only once its rows are gone.
# A redaction after them: it scrubs a version the copy may still serve as its head.
_STEPS: tuple[_Step, ...] = (
    _Step("erasure", _no_read, _erasure),
    _Step("memory_delete", _heads, _memory_delete, _delete_failed, _sweeps_audited),
    _Step(UNSERVED, _unserved_heads, _unserved_delete),
    _Step("redaction", _versions, _redaction),
    _Step("refusal", _held_fingerprints, _refusal_rows),
    _Step("blacklist", _held_patterns, _blacklist),
    _Step("grant_revoke", _grant_heads, _grant_revoke),
)
