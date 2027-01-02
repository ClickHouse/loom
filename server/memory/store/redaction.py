"""The in-place redaction of a historical memory version, of every profile
version built from that memory (live heads included), and of every derived copy
of their text.

A redaction replaces content bytes and keeps rows, so audit, history and
lineage still see that a version existed, who wrote it and when. What holds
the text of a version, and what this module scrubs:

  loom.memory / loom.memory_versions, the version row itself:
    `value`, `value_json` (the FINAL projection serves it while it is populated
    and `value` holds no object), `evidence` (a quote of the value),
    `rejection_reason` (a reviewer's words about the value, which can quote it; the
    row stays `rejected`), `entities` and `concepts` (terms extracted from it), and a
    set-aside note (a `set-aside-note:` tag, the words a person gave when setting the
    row aside), whose tag is dropped and every other tag kept.
    `value_preview` is MATERIALIZED from `value` and is recomputed by the mutation.
  loom.memory_embeddings, one row per identity, key, scope and model
    (`content_excerpt` and its lc/stem/lemma forms, `embedding`, `entities`,
    `concepts`), and loom.memory_chunks, the verbatim chunks of a long value
    (`content`, `caption`, `embedding`):
    these are keyed per key, not per version, and hold the text of whichever
    version wrote them. Every row of the key that does not hold the live head's
    text is deleted: an embedding row judged by its real content hash (64
    lowercase hex) against the live head's, by its excerpt otherwise, a chunk by
    the chunks ClickHouse holds as live, or under Postgres, for a `memory.set`
    chunk, by the chunks the authority's live heads of the key write. That takes
    superseded versions merges have not dropped yet, retired chunks, and, when
    the key has no live head (it was deleted first, as a redaction of the newest
    text requires), all of them. The rows serving the live head are never
    touched, nor an embedding row a newer write stamped after the redaction
    began, unless it carries the redacted text, nor a fence that holds no text
    at all. Chunks carry no version: a write landing between the head read and
    the purge loses its chunks until it is written again.
  loom.memory_code_links, the key's links to code: a link made from another
    value of the key (a superseded or deleted row, or one the worker has not
    relinked yet) may hold `suggestion`, a rewrite of that value's text; it is
    blanked. The links made from the live head's value keep theirs.
  loom.derived_facts, the operands a `memory.bulk_set` entry states beside a version's
    value (`derived`), each stamped with the content hash of the memory row it was
    stated beside. The facts of the key stamped with the redacted version's hash are
    deleted, under whichever memory of the key and whichever version they were stated,
    and those stamped with none, as a build that does not name the column stores them:
    such a fact goes with any redaction of its key, one written from the live head too,
    and only an entry that writes a version of the key stores it again. The facts stated
    beside any other text of the key stay. No fact goes while the key's live head still
    holds the redacted text; a redaction of the copy that is left deletes them. Nothing
    is rebuilt, since no column tells a stated operand from an extracted one
    (`derived_fact_scrub`). Once every live process stores the hash, the
    `redacted_operand_sweep` worker deletes the same facts at every key that holds a
    redacted version, a page of keys at a time (`redacted_operand_keys`,
    `operand_page_scrubs`).
  loom.shared and loom.shared_versions, a copy promoted from the key: every version
    whose `value` is the redacted text is scrubbed in both tables and the key's search
    rows (scope 'shared') below the next shared version after the copy, or all of them
    for the newest, are deleted, unless the live head holds the text too
    (`shared_copies`, `scrub_shared_copies`). A version a merge of loom.shared folded
    away is found in loom.shared_versions. A copy an earlier redact scrubbed is reached
    again. Writes
    racing the redaction are listed on docs/features/memory/history-and-provenance.md.
  loom.memory_records, loom.memory_record_versions, loom.memory_record_fields and
    loom.memory_record_conflicts, the typed record of a decision, requirement,
    hypothesis or experiment: each kind's record op writes the version's row and a
    record of the same fields, in the kind's schema, under the same key and writer.
    The records of the redacted versions (`redaction_lineage.records_of_versions`) are
    deleted from the four tables, a conflict row by either record it names
    (`kind_record_scrubs`). The live head's record stays. A record of another schema
    that a caller wrote with `memory.record.write`, and one `memory.set_from_messages`
    projected from a transcript, are no version's copy.
  loom.decision_proposals, a version of a decision a source stated that waits for a
    reviewer: a proposal built on a deleted record (`base_record_id`) holds that record
    with the changes its source stated, and is deleted with it. The purge finds a
    proposal by that record only: no path accepts a proposal yet, and the one that makes
    an accepted proposal's record the key's new record must also find the proposal by
    the record it became. No path stores a proposal yet either, and the one that does
    must let a privacy purge below a live revision reach the proposals quoting a purged
    revision (the table is in `document_purge.WHOLE_ONLY`), for example by storing the quoted
    `doc_revision` and adding the table to `document_purge._FLOORED`.
  loom.memory_suggestions, a link or kind suggestion bound to the redacted version at
    either end: its `reason` and `quote` copy or paraphrase that text. A pending one gets
    a `dropped` version with both blanked, and every older version that still holds
    either, a decided suggestion's earlier pending ones included, is deleted
    (`link_suggestions.scrub_redacted`), unless the live head holds the text too.
  loom.memory_change_requests, what agents asked a person to change on the memory: a
    request quotes or answers the memory's text, so every request and decision on the key
    is deleted (`change_requests.purge_keys`), one on another version or an earlier or
    later memory of the key too.
  The user's profiles built from the memory: a profile worker writes what a
    model made of the user's facts and names the facts it read in the row's
    trace (`profile.fold:<label>:<memory ids>`). Every version whose trace
    names the redacted memory is scrubbed the same way, head included, since a
    trace names the memory and not its version (`profile_keys_built_from`).

Out of scope, with the reason:
  `tags`, `files`: caller-supplied labels, not the value's text; a set-aside note is
    the one tag scrubbed. A version holding the live head's text keeps its note, as it
    keeps its text.
  `content_sha256`: a hash, kept so audit rows still verify.
  loom.memory_evidence: the source transcript a fact was extracted from, not
    the memory; erasure owns it.
  loom.decision_sources: a mined decision's lineage edges. `record_ids` names the
    versions an edge supports, and its quotes are the source document's words, not the
    record: the decision cascade empties them once the document is removed for privacy,
    and so does an erasure.
  memory_belief_sources, memory_chunk_sources: links by id and hash, no text.
  loom.memory_event_refs: a branch ref holds one token of the text it was made from
    (a name with a `/`, `-` or `_`). A ref of text the key no longer holds is a
    tombstone, which the ref sweep purges after `tombstone_purge.TOMBSTONE_DAYS` (seven
    days); erasure covers the table.
  The entity graph tables: another plane, with its own erasure steps.
  The answer cache and the ask precedents quoting the key are deleted by the
  memory.redact handler.
  loom.memory_suggestion_rejections and loom.memory_suggestion_jobs: fingerprints, ids and
    identities, no text.
  A suggestion's `reason` that paraphrases a row of its prompt that is neither of its
    ends: no key finds it; it ages out with the suggestion (44 days at most) and goes
    with an erasure.
  Stored idempotency answers (24 hours) may quote the text in a peer's excerpt:
    a replay of the same request with the same key, by its own caller; an
    erasure removes them.

The version rows are rewritten with ALTER UPDATE (mutations_sync = 2), which stamps
each with the redaction's time and reason; a row an `anonymize` expiry stamped keeps
its stored reason (`_REDACTED_REASON`). Each derived-row purge has a count twin over
the same predicate, so a second run finds nothing.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, NamedTuple
from uuid import UUID

from server.core import ch_params, label_scope, naming, pg
from server.core.ch import decision_reads, mutate_org, sequential_reads, statement_ceilings
from server.core.hashing import hash_text
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.core.vectors.index import state as index_state
from server.memory.domain.decision_schema import SCHEMA_NAME as DECISION_SCHEMA
from server.memory.domain.delete_marks import TRACE_BODY_SQL
from server.memory.domain.expire_reasons import (
    ANONYMIZED_HISTORY_REASON,
    ANONYMIZED_REASON,
    ANONYMIZED_SHA,
)
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.record_kinds import SET_ASIDE_NOTE
from server.memory.domain.redaction_lineage import (
    REDACTED_VALUE,
    OperandKey,
    RecordStamp,
    Version,
    is_content_hash,
    later_copies,
)
from server.memory.domain.sealed_memory import SCRUBBED
from server.memory.domain.search_types import SHARED_AGENT
from server.memory.domain.set_chunk_session import set_chunk_session_id
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX, MEMORY_INDEX
from server.memory.store import pg_memory, pg_records
from server.memory.store.rows import IdentityKey
from server.memory.store.sql import _SEQUENTIAL

# The tags a scrub keeps: every one but a set-aside note, free text a person wrote.
_NOTE_DROPPED = f"tags = arrayFilter(t -> NOT startsWith(t, '{SET_ASIDE_NOTE}'), tags)"
# Each rewrite is spelled out per table, so the mutation inventory test sees it.
_MEMORY_SCRUB = f"""ALTER TABLE loom.memory UPDATE
    value = '"[REDACTED]"', value_json = '{{}}', evidence = '', rejection_reason = '',
    entities = [], concepts = [], {_NOTE_DROPPED}"""
_VERSIONS_SCRUB = f"""ALTER TABLE loom.memory_versions UPDATE
    value = '"[REDACTED]"', value_json = '{{}}', evidence = '', rejection_reason = '',
    entities = [], concepts = [], {_NOTE_DROPPED}"""
# The derived rows that do not serve the live head are deleted, not rewritten:
# an UPDATE of memory_embeddings leaves patch parts that switch the fact leg's
# codes-first read off, and the erasure purges delete these tables the same
# way (a lightweight DELETE writes only the row mask; the bytes leave at the
# part's next merge).
_EMBEDDINGS_PURGE = "DELETE FROM loom.memory_embeddings"
_PURGE_ACTOR = "process:memory-redact"
# Public for the scrubs built elsewhere: `run_scrubs` follows a Scrub whose delete is this
# one with a purge request for the chunk index.
CHUNKS_PURGE = "DELETE FROM loom.memory_chunks"
# The index whose copies a delete leaves behind, by the delete.
_PURGED = {_EMBEDDINGS_PURGE: MEMORY_INDEX, CHUNKS_PURGE: MEMORY_CHUNK_INDEX}
# A kind's record is deleted whole, as the version's other derived rows are: the
# redacted version row is the marker that a version existed.
_RECORDS_PURGE = "DELETE FROM loom.memory_records"
_RECORD_VERSIONS_PURGE = "DELETE FROM loom.memory_record_versions"
_RECORD_FIELDS_PURGE = "DELETE FROM loom.memory_record_fields"
_RECORD_CONFLICTS_PURGE = "DELETE FROM loom.memory_record_conflicts"
_PROPOSALS_PURGE = "DELETE FROM loom.decision_proposals"
# A cached code.ask answer is deleted whole: the table carries a vector column a mutation
# would rewrite.
_CODE_ANSWERS_PURGE = "DELETE FROM loom.code_answers"
# A key's records of the kind schemas named: the sort-key prefix of loom.memory_records,
# loom.memory_record_versions and loom.memory_record_conflicts.
_KIND_KEY = (
    "org = {org:String} AND namespace = {ns:String} "
    "AND schema_name IN {schemas:Array(String)} AND memory_key = {key:String}"
)
# not a setting: the records one writer holds at one key, every one of them needed; a key
# past it is a defect, not a page
_KEY_RECORDS_MAX = 200_000
# A decision key's proposals built on one of the records (`base_record_id`, the record
# each would supersede).
_PROPOSALS_OF_KEY = (
    "org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String} "
    "AND base_record_id IN {ids:Array(String)}"
)
_LINKS_SCRUB = "ALTER TABLE loom.memory_code_links UPDATE suggestion = '', judged_hash = ''"
# A fact is deleted whole, as the key's search rows are.
_FACTS_PURGE = "DELETE FROM loom.derived_facts"
# The keys one page of the redacted operand sweep reads (`redacted_operand_keys`).
# not a setting: the heads a page reads one by one, and the operands its delete names
OPERAND_PAGE = 200
_SHARED_SCRUB = """ALTER TABLE loom.shared UPDATE value = '"[REDACTED]"'"""
# The history of shared copies holds each version too: `loom.shared_versions_mv` copies
# an insert, never a mutation.
_SHARED_VERSIONS_SCRUB = """ALTER TABLE loom.shared_versions UPDATE value = '"[REDACTED]"'"""
# A row an `anonymize` expiry stamped: its stored reason starts with the expiry's marker.
# The version the expiry wrote holds it, and so does each copy of that version.
_EXPIRY_STAMPED = "startsWith(redaction_reason, {anonymized:String})"
# The reason a stamped row takes: its stored one, whole, on a row an expiry stamped, the
# call's on any other (`expire_reasons.redacted_reason`). An assignment of an
# ALTER ... UPDATE reads the stored row, so the test is of the reason the row held.
_REDACTED_REASON = f"if({_EXPIRY_STAMPED}, redaction_reason, {{rb:String}})"
_MARK_REDACTED = f", redacted_at = {{ts:DateTime}}, redaction_reason = {_REDACTED_REASON}"
# The memory's versions on its key, and the named one.
_KEY = (
    "namespace = {ns:String} AND agent = {agent:String} AND user_id = {u:String}"
    " AND session_id = {sid:String} AND memory_key = {key:String} AND memory_id = {mid:UUID}"
)
_NAMED = _KEY + " AND version = {v:UInt64}"
# Under Postgres a version already redacted keeps its first time and reason, as its Postgres
# rows do (storage-authority.md, "Redaction"). A row an expiry stamped takes each call's
# time, as its Postgres rows do (`pg_memory._redacted_in`).
_STAMPS_ANEW = "redacted_at IS NULL OR (" + _NAMED + ") OR " + _EXPIRY_STAMPED
_MARK_FIRST_REDACTED = (
    f", redacted_at = if({_STAMPS_ANEW}, {{ts:DateTime}}, redacted_at)"
    f", redaction_reason = if({_STAMPS_ANEW}, {_REDACTED_REASON}, redaction_reason)"
)
# The user's profile versions whose trace names the memory among those they were
# built from (`profile.fold:<label>:<id>,<id>,...`, a move's marker after it).
# Redacted versions count too: a retried redact must reach the same profile keys as the
# call that failed. The builders write only under agent '-', which lets the sort key
# prune to the user.
_BUILT_FROM = f"""namespace = {{ns:String}} AND agent = '-' AND user_id = {{u:String}}
  AND memory_type = 'profile'
  AND startsWith(source_trace, 'profile.fold:')
  AND has(splitByRegexp('[:,]', {TRACE_BODY_SQL}), toString({{mid:UUID}}))"""
# A profile version a builder folded, whichever memories it was built from, told by its
# columns as `_BUILT_FROM` tells it. A redaction of one of those memories stamps it and
# names no operand at its key.
_FOLDED_PROFILE = (
    "agent = '-' AND memory_type = 'profile' AND startsWith(source_trace, 'profile.fold:')"
)
# A version the scrub has yet to clear: not redacted, or redacted with its rejection
# reason left, as a build one release behind leaves it, or one an `anonymize` expiry
# stamped, which can hold the columns a redaction clears. A row an expiry stamped keeps its
# reason, so it stays such a version: every call that reaches it rewrites it and stamps it
# with its own time, as it does the named version.
_UNSCRUBBED = "(redacted_at IS NULL OR rejection_reason != '' OR " + _EXPIRY_STAMPED + ")"
# The named version and the later versions of its key that copy its text, by the key; the
# profile versions built from the memory. The copies (`redaction_lineage.later_copies`) are
# a contiguous run of the key's versions, so they bind as a range ending at {last}: a list
# outgrows a form field. The named version takes the latest call's time and reason
# (`_REDACTED_REASON`), and so does a copy or a profile version an expiry stamped; any other
# copy or profile version already scrubbed keeps its first.
_REDACTED_ROWS = (
    "org = {org:String}\n"
    "  AND ((" + _KEY + " AND (version = {v:UInt64}"
    " OR (version > {v:UInt64} AND version <= {last:UInt64} AND " + _UNSCRUBBED + ")))"
    " OR (" + _UNSCRUBBED + " AND " + _BUILT_FROM + "))"
)
# A version an `anonymize` expiry wrote, or a copy of one: stamped, with the hash of the
# value the expiry writes.
_SHELL = "redacted_at IS NOT NULL AND content_sha256 = {shell:String}"
# The columns a redaction clears (`SCRUBBED`) that a shell can hold beside its marker. The
# value is not one of them: the row's content hash tells it.
_BESIDE_MARKER = {c: cleared for c, cleared in SCRUBBED.items() if c not in ("value", "value_json")}
# A row that still holds one of those columns, or a set-aside note.
_HOLDS_CLEARED = (
    "("
    + " OR ".join(
        f"{column} != ''" if isinstance(cleared, str) else f"notEmpty({column})"
        for column, cleared in _BESIDE_MARKER.items()
    )
    + f" OR arrayExists(t -> startsWith(t, '{SET_ASIDE_NOTE}'), tags))"
)
# One hash of what a row holds in those columns and in its set-aside notes: two rows of a
# key with one hash hold the same in each of them.
_BESIDE_MARKER_HASH = (
    f"cityHash64({', '.join(_BESIDE_MARKER)}, "
    f"arrayFilter(t -> startsWith(t, '{SET_ASIDE_NOTE}'), tags))"
)
# A shell or a copy of one that still holds such a column.
_HOLDING_SHELL = f"{_EXPIRY_STAMPED} AND {_SHELL} AND {_HOLDS_CLEARED}"
# What the scrub below an anonymized version still owes a row it names: its text, or the
# columns a shell or a copy of one holds beside its marker.
_HISTORY_OWED = f"(redacted_at IS NULL OR ({_HOLDING_SHELL}))"
# The stamp of that scrub: a row an expiry stamped keeps its time and its reason, any
# other takes the scrub's time and the history reason, bare.
_MARK_HISTORY = (
    f", redacted_at = if({_EXPIRY_STAMPED}, redacted_at, {{ts:DateTime}})"
    f", redaction_reason = if({_EXPIRY_STAMPED}, redaction_reason, {{history:String}})"
)
# A version by its sort key in `loom.memory_versions`, and a list of them as one stamp
# binds it.
_VERSION_KEY = "(org, namespace, agent, user_id, session_id, memory_key, version)"
_VERSION_KEYS = "Tuple(String, String, String, String, String, String, UInt64)"
# The `memory.set` chunk rows of a list of (agent, user_id, memory key, chunk session).
_SET_CHUNKS = (
    "org = {org:String} AND namespace = {ns:String} AND session_id IN {sessions:Array(String)} "
    "AND (agent, user_id, parent_memory_key, session_id) "
    "IN {owned:Array(Tuple(String, String, String, String))}"
)
# The keys after {a}, {u}, {s}, {k} under the names {nss}, the two a namespace's keys are
# held under: the primary key takes the agent bound, and the tuple leaves out the keys of
# that agent already read.
_KEYS_AFTER = (
    "org = {org:String} AND namespace IN {nss:Array(String)} AND agent >= {a:String} "
    "AND (agent, user_id, session_id, memory_key) "
    "> ({a:String}, {u:String}, {s:String}, {k:String})"
)
# The versions of {keys} under the names {nss}, and a version's stored key.
_OF_KEYS = (
    "org = {org:String} AND namespace IN {nss:Array(String)} "
    "AND (agent, user_id, session_id, memory_key) "
    "IN {keys:Array(Tuple(String, String, String, String))}"
)
_STORED_KEY = "namespace, agent, user_id, session_id, memory_key"
_STORED_KEYS = "Tuple(String, String, String, String, String)"
# not a setting: the versions one statement of `history_of_keys` answers, a page of
# `OPERAND_PAGE` keys of a hundred versions each; a page that holds more is taken in part
HISTORY_ROWS = 20_000
# not a setting: the memory one read of the scrub below an anonymized version may hold, a
# page's history or a namespace's candidate keys. A read past it is refused as the
# statement's own, which the scrub steps past, where the memory other queries share
# running out is the store's failure (`ch_errors.store_wide`) and ends its pass.
SCRUB_READ_MEMORY: Final = 1 << 30
# not a setting: the group state past which the candidate read spills to disk, a quarter
# of its bound, so a namespace of any number of keys is grouped inside the bound
_CANDIDATES_SPILL: Final = SCRUB_READ_MEMORY // 4


@dataclass(frozen=True)
class Scrub:
    """One table's rewrite: `update` is the ALTER ... UPDATE or DELETE FROM
    head, and `where` selects the rows that still hold text. `reported`, when set, is a
    condition on those rows, its parameters among `params`: the rewrite takes every row,
    and the number `run_scrubs` answers is of the rows that meet the condition, read by
    the statement that counts them all."""

    table: str
    update: str
    where: str
    params: dict[str, Any] = field(default_factory=dict)
    reported: str = ""

    def count_sql(self) -> str:
        share = f", countIf({self.reported}) AS reported" if self.reported else ""
        return f"SELECT count() AS n{share} FROM {self.table} WHERE {self.where}"

    def update_sql(self) -> str:
        sync = "mutations_sync" if self.update.startswith("ALTER") else "lightweight_deletes_sync"
        return f"{self.update}\nWHERE {self.where}\nSETTINGS {sync} = 2"


async def run_scrubs(
    scrubs: list[Scrub], *, apply: bool, windowed: bool = False, ch: _CHClient | None = None
) -> dict[str, int]:
    """Rows holding text per table, or those of them a scrub reports (`Scrub.reported`);
    with `apply`, rewrite them (a table whose count is 0 is not rewritten). A delete of
    search documents, or of memory chunks, is followed by a purge request for their
    namespace's index (`_PURGED`): the memory vector index and the memory chunk index hold
    copies of their vectors, which the index's next audit drops with a rebuild. Until then
    no search serves one, since a search takes its rows from `loom.memory_embeddings` and
    `loom.memory_chunks`. With `windowed` the request joins the namespace's purge window
    (`index_state.request_purge_within`), which answers every automatic purge of the
    window with one rebuild: what a background pass asks for."""
    ch = ch or _default_client()
    counts: dict[str, int] = {}
    for s in scrubs:
        row = await ch.query_one(s.count_sql(), params=s.params) or {}
        n = int(row.get("n") or 0)
        reported = int(row.get("reported") or 0) if s.reported else n
        counts[s.table] = counts.get(s.table, 0) + reported
        if apply and n:
            orgs = [s.params["org"]] if "org" in s.params else None
            await mutate_org(orgs, s.update_sql(), params=s.params, client=ch)
            if (spec := _PURGED.get(s.update)) is not None:
                # Each request is called by name: the delete-site census reads it here.
                place = (s.params["org"], s.params["ns"])
                if windowed:
                    await index_state.request_purge_within(spec, *place, actor=_PURGE_ACTOR, ch=ch)
                else:
                    await index_state.request_purge(spec, *place, actor=_PURGE_ACTOR, ch=ch)
    return counts


async def delete_by_key(
    table: str,
    where: str,
    params: dict[str, Any],
    *,
    reported: str = "",
    ch: _CHClient | None = None,
) -> int:
    """Delete `table`'s rows matching `where`; the number deleted (none: no
    mutation is issued), or the number of them that meet `reported` when it is given
    (`Scrub.reported`)."""
    counts = await run_scrubs(
        [Scrub(table, f"ALTER TABLE {table} DELETE", where, params, reported=reported)],
        apply=True,
        ch=ch,
    )
    return counts[table]


async def delete_llm_response_cache_by_key(
    org: str, memory_key: str, *, namespace: str, ch: _CHClient | None = None
) -> int:
    """`memory.redact`: every cached answer of the org whose window held the redacted
    key leaves with the value it quoted. Answers the number of them an ask of
    `namespace`, the redacted memory's, stored: the others are answers to asks of other
    namespaces."""
    return await delete_by_key(
        "loom.llm_response_cache",
        "org = {org:String} AND has(window_keys, {key:String})",
        {"org": org, "key": memory_key, "ns": namespace},
        reported="namespace = {ns:String}",
        ch=ch,
    )


async def delete_code_answers_by_key(
    org: str, memory_key: str, *, namespace: str, ch: _CHClient | None = None
) -> int:
    """`memory.redact`: every cached code.ask answer of the org whose memory excerpts held
    the redacted key, its tombstone versions included. Answers the number of them written
    from the memory of `namespace`, the redacted memory's (`memory_namespace`): the others
    quote a key of the same name in another namespace. The count that decides whether to
    delete reads sequentially, so it sees an answer another replica just stored. A
    lightweight delete, gone from every replica's reads when this returns: the table
    carries a vector column a mutation would rewrite."""
    where = "org = {org:String} AND has(memory_keys, {key:String})"
    scrub = Scrub(
        "loom.code_answers",
        _CODE_ANSWERS_PURGE,
        where,
        {"org": org, "key": memory_key, "ns": namespace},
        reported="memory_namespace = {ns:String}",
    )
    with sequential_reads():
        counts = await run_scrubs([scrub], apply=True, ch=ch)
    return counts["loom.code_answers"]


async def delete_code_answers_quoting(
    org: str, keys: list[str], *, ch: _CHClient | None = None
) -> None:
    """Every cached code.ask answer whose memory excerpts held any of `keys`: one
    lightweight delete, which the asking request does not wait on."""
    await mutate_org(
        [org],
        "DELETE FROM loom.code_answers "
        "WHERE org = {org:String} AND hasAny(memory_keys, {keys:Array(String)}) "
        "SETTINGS lightweight_deletes_sync = 0",
        params={"org": org, "keys": keys},
        client=ch or _default_client(),
    )


async def keys_redacted(
    org: str, namespace: str, keys: list[str], *, ch: _CHClient | None = None
) -> bool:
    """Whether any of `keys` in `namespace` has a redacted version. Read sequentially:
    a stamp another replica just wrote must be seen. A guard: every version of the
    namespace's names counts, one the request may not read too."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "keys": keys}
    sql = await label_scope.filled(
        "SELECT 1 AS hit FROM loom.memory_versions "
        "WHERE org = {org:String} AND /*key*/ "
        "AND memory_key IN {keys:Array(String)} AND redacted_at IS NOT NULL LIMIT 1",
        params,
        org=org,
        targets=[namespace],
        table="loom.memory_versions",
    )
    with sequential_reads():
        row = await ch.query_one(sql, params=params)
    return row is not None


async def delete_ask_precedents_by_key(
    org: str, memory_key: str, *, namespace: str, ch: _CHClient | None = None
) -> int:
    """`memory.redact`: every precedent of the org that lists the redacted key, for a
    row of its window, a ranked row its window leaves out or a citation. Answers the
    number of them an ask of `namespace`, the redacted memory's, stored, as
    `delete_llm_response_cache_by_key` does."""
    return await delete_by_key(
        "loom.memory_ask_precedents",
        "org = {org:String} AND has(arrayConcat(window_keys, cited_keys), {key:String})",
        {"org": org, "key": memory_key, "ns": namespace},
        reported="namespace = {ns:String}",
        ch=ch,
    )


async def redact_versions(
    key: IdentityKey,
    memory_id: str,
    version: int,
    *,
    when: datetime,
    reason_blob: str,
    head: tuple[str, int] | None,
    profiles: Sequence[tuple[str, str]],
    ch: _CHClient | None = None,
) -> list[int]:
    """Scrub the named (memory_id, version) of `key`, the later versions of the key that
    copy its text and the user's profile versions built from the memory, in two mutations
    on loom.memory and memory_versions. Under Postgres its rows are scrubbed first, only
    while the key's live head is still `head`, with the heads of `profiles` locked: the
    (session_id, memory_key) of the user's profile keys built from the memory
    (`profile_keys_built_from`). A row it stamps takes `reason_blob`, or keeps its stored
    reason where an `anonymize` expiry stamped it (`_REDACTED_REASON`); such a row, the
    named version, a copy or a profile version, is cleared and stamped with `when` by every
    call, under either authority. Returns the later copies scrubbed."""
    ch = ch or _default_client()
    org, namespace, agent, user_id, session_id, memory_key = key
    if pg.enabled():
        # ClickHouse's versions of the key, which hold those past the journal's horizon.
        delivered = await _key_history(key, memory_id, version, settings="", ch=ch)
        leases, copies = await pg_memory.redact(
            key,
            memory_id,
            version,
            when=when,
            reason_blob=reason_blob,
            head=head,
            delivered=delivered,
            profiles=profiles,
        )
        # A publisher of the old text still in flight lands before ClickHouse is scrubbed.
        await pg.wait_out(leases)
        mark = _MARK_FIRST_REDACTED
    else:
        live = head[1] if head and UUID(str(head[0])) == UUID(str(memory_id)) else None
        history = await _key_history(key, memory_id, version, settings=_SEQUENTIAL, ch=ch)
        copies = later_copies(history, version, live=live)
        mark = _MARK_REDACTED
    params = {
        "org": org,
        "ns": namespace,
        "agent": agent,
        "u": user_id,
        "sid": session_id,
        "key": memory_key,
        "mid": memory_id,
        "v": version,
        "last": max(copies, default=version),
        "ts": when,
        "rb": reason_blob,
        "anonymized": ANONYMIZED_REASON,
    }
    for update in (_MEMORY_SCRUB, _VERSIONS_SCRUB):
        await mutate_org(
            [org],
            f"{update}{mark}\nWHERE {_REDACTED_ROWS}\nSETTINGS mutations_sync = 2",
            params=params,
            client=ch,
        )
    return copies


async def _key_history(
    key: IdentityKey,
    memory_id: str,
    version: int,
    *,
    settings: str,
    ch: _CHClient,
) -> list[Version]:
    """The key's versions of the memory in ClickHouse from `version` on, ascending: what
    `redaction_lineage.later_copies` follows. No lock holds the key here: a restore of the
    redacted text landing during the redaction is a copy and is scrubbed too, so the text
    does not come back."""
    org, namespace, agent, user_id, session_id, memory_key = key
    rows = await ch.query_all(
        f"""
        SELECT version, toStringCutToZero(content_sha256) AS sha FROM loom.memory_versions
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND agent = {{agent:String}}
          AND user_id = {{u:String}} AND session_id = {{sid:String}}
          AND memory_key = {{key:String}} AND memory_id = {{mid:UUID}} AND version >= {{v:UInt64}}
        ORDER BY version {settings}
        """,
        params={
            "org": org,
            "ns": namespace,
            "agent": agent,
            "u": user_id,
            "sid": session_id,
            "key": memory_key,
            "mid": memory_id,
            "v": version,
        },
    )
    return [Version(int(r["version"]), str(r["sha"])) for r in rows]


async def key_versions(
    key: IdentityKey, memory_ids: Sequence[str], *, ch: _CHClient | None = None
) -> list[Version]:
    """Every version of `key` with its content hash, whether it deletes the key and whether
    a redaction scrubbed it, under any memory id (a key written again after a delete takes
    a new one), in no order: the stamps a kind's records are matched to. Under the
    Postgres authority the journal's versions of `memory_ids` under the key are added, so
    a version not yet delivered to ClickHouse counts."""
    ch = ch or _default_client()
    org, namespace, agent, user_id, session_id, memory_key = key
    rows = await ch.query_all(
        f"""
        SELECT version, toStringCutToZero(content_sha256) AS sha,
               tombstoned_at IS NOT NULL AS tomb, redacted_at IS NOT NULL AS red
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND agent = {{agent:String}}
          AND user_id = {{u:String}} AND session_id = {{sid:String}}
          AND memory_key = {{key:String}}
        {_SEQUENTIAL}
        """,
        params={
            "org": org,
            "ns": namespace,
            "agent": agent,
            "u": user_id,
            "sid": session_id,
            "key": memory_key,
        },
    )
    versions = [
        Version(
            int(r["version"]), str(r["sha"]), tombstoned=bool(r["tomb"]), redacted=bool(r["red"])
        )
        for r in rows
    ]
    if pg.enabled():
        versions += await pg_memory.key_versions(key, memory_ids)
    return versions


async def kind_records(
    key: IdentityKey,
    schemas: Sequence[str],
    *,
    current: bool = False,
    ch: _CHClient | None = None,
) -> list[RecordStamp]:
    """The records of the kind `schemas` that `key`'s writer wrote under the key, each with
    its schema, the first version stamp it was written at, its fields as first written, or
    with `current` as they stand at its latest version, and the removal entries of its
    latest version, oldest first. A kind's record op links no memory, so a record with a
    `memory_id` is a caller's own and is not read. The current rows are read with the
    version mirror: a copy a write left after a purge of the mirror is still found. Under
    Postgres the writer's head of the key and the rows the namespace's pending record jobs
    carry count too: a record whose send failed is in no ClickHouse table. A key holding
    more than `_KEY_RECORDS_MAX` records raises."""
    org, namespace, agent, user_id, session_id, memory_key = key
    writer = (
        f"{_KIND_KEY} AND identity_agent = {{agent:String}} "
        "AND user_id = {u:String} AND session_id = {sid:String} AND memory_id IS NULL"
    )
    fields = "argMax" if current else "argMin"
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT toString(record_id) AS rid, any(schema_name) AS schema,
               min(version) AS first_version, max(version) AS last_version,
               {fields}(record_json, version) AS fields,
               argMax(reach_removed, version) AS removed
        FROM (
            SELECT record_id, schema_name, version, record_json, reach_removed
            FROM loom.memory_record_versions WHERE {writer}
            UNION ALL
            SELECT record_id, schema_name, version, record_json, reach_removed
            FROM loom.memory_records WHERE {writer}
        )
        GROUP BY record_id
        ORDER BY first_version, rid
        LIMIT {{lim:UInt32}}
        {_SEQUENTIAL}
        """,
        {
            "org": org,
            "ns": namespace,
            "schemas": sorted(schemas),
            "key": memory_key,
            "agent": agent,
            "u": user_id,
            "sid": session_id,
            "lim": _KEY_RECORDS_MAX + 1,
        },
    )
    if len(rows) > _KEY_RECORDS_MAX:
        raise RuntimeError(f"key {memory_key!r} holds more than {_KEY_RECORDS_MAX} records")
    stamps = [
        RecordStamp(
            str(r["rid"]),
            int(r["first_version"]),
            str(r["fields"]),
            str(r["schema"]),
            _removals(r.get("removed")),
        )
        for r in rows
    ]
    if not pg.enabled():
        return stamps
    # Each ClickHouse record with the latest version its copies hold, as `current` picks.
    read = [(s, int(r["last_version"])) for s, r in zip(stamps, rows, strict=True)]
    read += [(s, s.first_version) for s in await _postgres_records(key, sorted(schemas))]
    return _each_once(read, current=current)


def _each_once(read: Sequence[tuple[RecordStamp, int]], *, current: bool) -> list[RecordStamp]:
    """Each record of `read` (each copy of a record, with the latest version it holds)
    once: at the first version any copy holds, with the fields of the copy written first,
    or with `current` of the copy written last, and the removal entries of every copy, so
    a reader is counted served a record only when every store would serve it; oldest
    first."""
    copies: dict[str, list[tuple[RecordStamp, int]]] = {}
    for stamp, last in read:
        copies.setdefault(stamp.record_id, []).append((stamp, last))
    out: list[RecordStamp] = []
    for held in copies.values():
        chosen = max(held, key=_written_last) if current else min(held, key=_written_first)
        first = min(stamp.first_version for stamp, _ in held)
        removed = tuple(sorted({e for stamp, _ in held for e in stamp.reach_removed}))
        out.append(chosen[0]._replace(first_version=first, reach_removed=removed))
    return sorted(out, key=lambda r: (r.first_version, r.record_id))


def _removals(stored: Any) -> tuple[str, ...]:
    """The removal entries a read row carries, () for none."""
    return tuple(str(e) for e in stored or ())


def _written_first(copy: tuple[RecordStamp, int]) -> int:
    """The version a copy of a record was first written at."""
    return copy[0].first_version


def _written_last(copy: tuple[RecordStamp, int]) -> int:
    """The latest version a copy of a record holds."""
    return copy[1]


async def _postgres_records(key: IdentityKey, schemas: list[str]) -> list[RecordStamp]:
    """The writer's head of the key and its rows the namespace's pending record jobs
    carry, each of a record no caller linked to a memory, with its removal entries: a
    pending row's own, and a head's writer's memory row's, by which a read judges it."""
    org, namespace, agent, user_id, session_id, memory_key = key
    who = (agent, user_id, session_id)
    heads = await pg_records.writer_heads(org, namespace, [memory_key], schemas, who)
    rows = await pg_records.pending_records(org, namespace, [memory_key], schemas, who)
    held = [
        RecordStamp(h.record_id, h.version, h.record_json, h.schema_name, h.reach_removed)
        for h in heads
        if h.memory_id is None
    ]
    return held + [
        RecordStamp(
            str(r["record_id"]),
            int(r["version"]),
            str(r["record_json"]),
            str(r["schema_name"]),
            _removals(r.get("reach_removed")),
        )
        for r in rows
        if r.get("memory_id") is None
    ]


def kind_record_scrubs(
    org: str, namespace: str, memory_key: str, record_ids: Sequence[str], schemas: Sequence[str]
) -> list[Scrub]:
    """The purges of the records `record_ids` of one key, each of one of the kind
    `schemas`: every row of each record in the three record tables, every conflict row
    of the key that names one as its prior or incoming record (it holds that record's value
    of the field), and for a decision every proposal of the key built on one (its record
    is that record with the changes its source stated). The version mirror goes last:
    `kind_records` reads it, so a repeat finds again the records of a purge that failed
    before it."""
    ids = sorted(record_ids)
    named = sorted(schemas)
    keyed = {"org": org, "ns": namespace, "schemas": named, "key": memory_key, "ids": ids}
    of_key = f"{_KIND_KEY} AND record_id IN {{ids:Array(UUID)}}"
    of_decision = {"org": org, "ns": namespace, "key": memory_key, "ids": ids}
    proposals = (
        [Scrub("loom.decision_proposals", _PROPOSALS_PURGE, _PROPOSALS_OF_KEY, of_decision)]
        if DECISION_SCHEMA in named
        else []
    )
    return [
        Scrub("loom.memory_records", _RECORDS_PURGE, of_key, keyed),
        Scrub(
            "loom.memory_record_fields",
            _RECORD_FIELDS_PURGE,
            "org = {org:String} AND namespace = {ns:String} "
            "AND schema_name IN {schemas:Array(String)} AND record_id IN {ids:Array(UUID)}",
            {"org": org, "ns": namespace, "schemas": named, "ids": ids},
        ),
        Scrub(
            "loom.memory_record_conflicts",
            _RECORD_CONFLICTS_PURGE,
            f"{_KIND_KEY} AND (prior_record_id IN {{ids:Array(UUID)}} "
            "OR incoming_record_id IN {ids:Array(UUID)})",
            keyed,
        ),
        *proposals,
        Scrub("loom.memory_record_versions", _RECORD_VERSIONS_PURGE, of_key, keyed),
    ]


async def purge_kind_records(
    org: str,
    namespace: str,
    memory_key: str,
    record_ids: Sequence[str],
    schemas: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Delete the records `record_ids` of one key, of the kind `schemas`, from every record
    table. The counts that decide whether a statement runs read sequentially, so they see
    a row another replica just wrote. Under Postgres their heads and their rows in the
    record jobs go first, and every send of those rows that may still land is waited out,
    so no send writes them back after the purge."""
    if pg.enabled():
        await pg_records.purge_records(org, namespace, memory_key, record_ids, schemas)
    with sequential_reads():
        await run_scrubs(
            kind_record_scrubs(org, namespace, memory_key, record_ids, schemas), apply=True, ch=ch
        )


async def profile_keys_built_from(
    org: str, namespace: str, user_id: str, memory_id: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The user's profile keys with a version built from `memory_id`, redacted or
    not, each with the newest such version. Under the Postgres authority the journal's are
    added, so a lock on a profile key whose version is not yet in ClickHouse still refuses
    the redact."""
    ch = ch or _default_client()
    delivered: list[dict[str, Any]] = await ch.query_all(
        f"""
        SELECT agent, session_id, memory_key, max(version) AS newest
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND {_BUILT_FROM}
        GROUP BY agent, session_id, memory_key
        ORDER BY agent, session_id, memory_key
        """,
        params={"org": org, "ns": namespace, "u": user_id, "mid": memory_id},
    )
    if not pg.enabled():
        return delivered
    newest: dict[tuple[str, str, str], int] = {}
    for r in [
        *delivered,
        *await pg_memory.profile_keys_built_from(org, namespace, user_id, memory_id),
    ]:
        k = (str(r["agent"]), str(r["session_id"]), str(r["memory_key"]))
        newest[k] = max(newest.get(k, 0), int(r["newest"]))
    return [
        {"agent": a, "session_id": s, "memory_key": m, "newest": v}
        for (a, s, m), v in sorted(newest.items())
    ]


async def _live_texts(
    ch: _CHClient, org: str, ns: str, agent: str, user_id: str, session_id: str, key: str
) -> tuple[list[str], list[str]]:
    """The excerpts of the key's live embedding rows and the hashes of its live
    chunks: the text a scrub must leave in place."""
    params = {"org": org, "ns": ns, "a": agent, "u": user_id, "s": session_id, "k": key}
    excerpts = await ch.query_all(
        """
        SELECT DISTINCT content_excerpt AS t FROM loom.memory_embeddings FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND agent = {a:String}
          AND user_id = {u:String} AND session_id = {s:String} AND memory_key = {k:String}
          AND tombstoned_at IS NULL
        """,
        params=params,
    )
    chunks = await ch.query_all(
        """
        SELECT DISTINCT content_sha256 AS t FROM loom.memory_chunks FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND agent = {a:String}
          AND user_id = {u:String} AND parent_memory_key = {k:String}
          AND tombstoned_at IS NULL
        """,
        params=params,
    )
    return [str(r["t"]) for r in excerpts], [hash_text(r["t"]) for r in chunks]


async def set_chunk_count(
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    memory_key: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """One past the highest index of the key's `memory.set` chunk rows, retired ones
    included (0 with none): how far a plan of a live head must reach to name every chunk
    it wrote."""
    ch = ch or _default_client()
    row = await ch.query_one(
        f"""
        SELECT ifNull(maxOrNull(chunk_index) + 1, 0) AS n FROM loom.memory_chunks
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND agent = {{a:String}}
          AND user_id = {{u:String}} AND session_id = {{s:String}}
          AND parent_memory_key = {{k:String}}
        {_SEQUENTIAL}
        """,
        params={
            "org": org,
            "ns": namespace,
            "a": agent,
            "u": user_id,
            "s": set_chunk_session_id(memory_key),
            "k": memory_key,
        },
    )
    return int((row or {}).get("n") or 0)


async def key_derivative_scrubs(
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    session_id: str,
    memory_key: str,
    *,
    head_live: bool,
    live_link_inputs: str = "",
    through: int | None,
    redacted_sha: str = "",
    live_sha: str = "",
    set_chunks_kept: Sequence[str] | None,
    ch: _CHClient | None = None,
) -> list[Scrub]:
    """The purges of one key's embedding and chunk rows that hold text the live head does
    not, and the blanking of its code links' suggestions not made from the live head's
    value (`live_link_inputs`), by the module docstring's rules.

    head_live: False when the key has no live head; every row is stale then.
    through: the redaction's version stamp; a hashed row stamped after it is a newer
        write's (None: no bound).
    redacted_sha / live_sha: the redacted version's and the live head's content hashes.
    set_chunks_kept: the chunk hashes the Postgres authority's live heads write; None on
        the ClickHouse authority."""
    ch = ch or _default_client()
    live_excerpts: list[str] = []
    live_chunks: list[str] = []
    if head_live:
        live_excerpts, live_chunks = await _live_texts(
            ch, org, namespace, agent, user_id, session_id, memory_key
        )
    ident = {"org": org, "ns": namespace, "a": agent, "u": user_id, "k": memory_key}
    bound: dict[str, Any] = {}
    hashed = "match(content_sha256, '^[0-9a-f]{64}$')"  # a real hash, as `is_content_hash`
    # Not the live head's text: by the row's real hash when it has one, else its excerpt.
    other_text = "content_excerpt NOT IN {live:Array(String)}"
    if head_live and is_content_hash(live_sha):
        other_text = f"if({hashed}, content_sha256 != {{ls:String}}, {other_text})"
        bound["ls"] = live_sha
    # Not a newer write's: a row without a real hash cannot be matched to a write, so it
    # is judged whenever it landed.
    not_newer = "1"
    if through is not None:
        not_newer = f"(version <= {{tv:UInt64}} OR NOT ({hashed}))"
        bound["tv"] = through
    # Or the redacted text itself, whenever it landed.
    redacted = "0"
    if is_content_hash(redacted_sha) and redacted_sha != live_sha:
        redacted = "content_sha256 = {rh:String}"
        bound["rh"] = redacted_sha
    # Never a fence: it holds no text (no excerpt, no terms, a placeholder vector) and
    # keeps an older vector in flight hidden under a 'high' head.
    not_fence = (
        "NOT (content_excerpt = '' AND embedding_dim = 0 AND empty(entities) AND empty(concepts))"
    )
    stale = f"((({other_text}) AND {not_newer}) OR {redacted}) AND {not_fence}"
    stale_chunk = "content_sha256 NOT IN {live:Array(FixedString(64))}"
    chunk_params: dict[str, Any] = {"live": live_chunks}
    if set_chunks_kept is not None:
        # ClickHouse may still hold an older value's chunks as live: a memory.set chunk is
        # judged by what the authority's heads write instead.
        stale_chunk = (
            "if(session_id = {ss:String}, "
            f"content_sha256 NOT IN {{kept:Array(FixedString(64))}}, {stale_chunk})"
        )
        chunk_params |= {"ss": set_chunk_session_id(memory_key), "kept": list(set_chunks_kept)}
    return [
        Scrub(
            "loom.memory_embeddings",
            _EMBEDDINGS_PURGE,
            "org = {org:String} AND namespace = {ns:String} AND agent = {a:String} "
            "AND user_id = {u:String} AND session_id = {s:String} "
            f"AND memory_key = {{k:String}} AND {stale}",
            {**ident, "s": session_id, "live": live_excerpts, **bound},
        ),
        Scrub(
            "loom.memory_chunks",
            CHUNKS_PURGE,
            "org = {org:String} AND namespace = {ns:String} AND agent = {a:String} "
            "AND user_id = {u:String} AND parent_memory_key = {k:String} "
            f"AND {stale_chunk}",
            {**ident, **chunk_params},
        ),
        Scrub(
            "loom.memory_code_links",
            _LINKS_SCRUB,
            "org = {org:String} AND namespace = {ns:String} AND agent = {a:String} "
            "AND user_id = {u:String} AND session_id = {s:String} AND memory_key = {k:String} "
            "AND suggestion != '' AND inputs_hash != {live:String}",
            {**ident, "s": session_id, "live": live_link_inputs},
        ),
    ]


def derived_fact_scrub(key: IdentityKey, sha: str) -> Scrub:
    """The purge of the derived facts stated beside the redacted text on `key`: the rows
    of `loom.derived_facts` at the key stamped with `sha`, the redacted version's content
    hash, under whichever memory of the key and whichever version they were stated, and
    those stamped with none, as a build that does not name the column stores them. A fact
    stated beside any other text of the key stays, the live head's among them. A `sha`
    that is not a real content hash (`is_content_hash`) names no text: it is not bound,
    and only the facts stamped with none go. The table sorts by (org, namespace, subject,
    predicate, category), so the count and the delete each read every row of the
    namespace in the columns they name; the delete is sent only when the count finds a
    fact (`run_scrubs`)."""
    org, namespace, agent, user_id, session_id, memory_key = key
    stated = "content_sha256 = ''"
    params = {
        "org": org,
        "ns": namespace,
        "a": agent,
        "u": user_id,
        "s": session_id,
        "k": memory_key,
    }
    if is_content_hash(sha):
        stated = "content_sha256 IN ('', {sha:String})"
        params["sha"] = sha
    return Scrub(
        "loom.derived_facts",
        _FACTS_PURGE,
        "org = {org:String} AND namespace = {ns:String} AND agent = {a:String} "
        "AND user_id = {u:String} AND session_id = {s:String} AND memory_key = {k:String} "
        f"AND {stated}",
        params,
    )


async def purge_derived_facts(key: IdentityKey, sha: str, *, ch: _CHClient | None = None) -> int:
    """Delete the derived facts stated beside the text of content hash `sha` on `key` and
    those of the key stored with no hash (`derived_fact_scrub`); returns how many the
    count found. The count, which decides whether the delete runs, reads sequentially, as
    `delete_code_answers_by_key` does. It finds the facts the table holds on the replica
    it reads: `write_derived_facts` does not wait for its rows to reach the table, and a
    repeat of the redaction deletes a fact stored later."""
    with sequential_reads():
        counts = await run_scrubs([derived_fact_scrub(key, sha)], apply=True, ch=ch)
    return counts["loom.derived_facts"]


class RedactedOperands(NamedTuple):
    """A key that holds operands a redaction of one of its versions names: where its
    writer stored them, and the content hashes of the key's redacted versions, a
    placeholder for a version stored with none."""

    agent: str
    user_id: str
    session_id: str
    memory_key: str
    stamped: tuple[str, ...]

    @property
    def key(self) -> OperandKey:
        return (self.agent, self.user_id, self.session_id, self.memory_key)


async def next_operand_namespace(
    after: tuple[str, str], *, ch: _CHClient | None = None
) -> tuple[str, str] | None:
    """The first (org, namespace) after `after`, in the table's order, that holds an
    operand; None past the last. `loom.derived_facts` sorts by them, so the read starts
    at the granule the bound is in and reads no row before it. The primary key takes the
    bound only spelled as `org > x OR (...)`, not as a tuple. A decision read: an answer
    of None ends the walk."""
    with sequential_reads(), decision_reads():
        row = await (ch or _default_client()).query_one(
            "SELECT org, namespace FROM loom.derived_facts "
            "WHERE org > {org:String} OR (org = {org:String} AND namespace > {ns:String}) "
            "ORDER BY org, namespace LIMIT 1",
            params={"org": after[0], "ns": after[1]},
        )
    return (str(row["org"]), str(row["namespace"])) if row else None


async def redacted_operand_keys(
    org: str, namespace: str, after: OperandKey, *, ch: _CHClient | None = None
) -> list[RedactedOperands]:
    """The next `OPERAND_PAGE` keys of `namespace` after `after`, in key order, that hold
    both a redacted version and an operand such a version names: one stored with no
    content hash, or with the hash of a redacted version of the key. Each comes with the
    hashes of its redacted versions. A version an `anonymize` expiry stamped is none of
    them, nor is one the scrub below it stamped (`stamp_history`): the expiry's marker or
    the history reason stamped it, not a redaction. Nor is a folded profile
    version (`_FOLDED_PROFILE`): a redaction of a memory it was built from stamps it and
    deletes no operand at its key. Both tables are read by (org, namespace), the prefix
    of their sort keys, in the columns named, the versions from the agent `after` names
    on; a version stored under the namespace's derived shadow is at another name, where
    no operand is stored. A decision read: a page shorter than `OPERAND_PAGE` ends the
    namespace."""
    with sequential_reads(), decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"""
            SELECT f.agent AS agent, f.user_id AS user_id, f.session_id AS session_id,
                   f.memory_key AS memory_key, any(v.stamped) AS stamped
            FROM loom.derived_facts AS f
            INNER JOIN (
                SELECT agent, user_id, session_id, memory_key,
                       groupUniqArray(toStringCutToZero(content_sha256)) AS stamped
                FROM loom.memory_versions
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND agent >= {{a:String}}
                  AND redacted_at IS NOT NULL AND NOT {_EXPIRY_STAMPED}
                  AND redaction_reason != {{history:String}}
                  AND NOT ({_FOLDED_PROFILE})
                GROUP BY agent, user_id, session_id, memory_key
            ) AS v ON f.agent = v.agent AND f.user_id = v.user_id
                  AND f.session_id = v.session_id AND f.memory_key = v.memory_key
            WHERE f.org = {{org:String}} AND f.namespace = {{ns:String}}
              AND (f.agent, f.user_id, f.session_id, f.memory_key)
                  > ({{a:String}}, {{u:String}}, {{s:String}}, {{k:String}})
              AND (f.content_sha256 = '' OR has(v.stamped, f.content_sha256))
            GROUP BY f.agent, f.user_id, f.session_id, f.memory_key
            ORDER BY f.agent, f.user_id, f.session_id, f.memory_key
            LIMIT {{lim:UInt32}}
            """,
            params={
                "org": org,
                "ns": namespace,
                "a": after[0],
                "u": after[1],
                "s": after[2],
                "k": after[3],
                "anonymized": ANONYMIZED_REASON,
                "history": ANONYMIZED_HISTORY_REASON,
                "lim": OPERAND_PAGE,
            },
        )
    return [
        RedactedOperands(
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            str(r["memory_key"]),
            tuple(sorted(str(sha) for sha in r["stamped"])),
        )
        for r in rows
    ]


def operand_page_scrubs(
    org: str, namespace: str, operands: Sequence[tuple[str, str, str, str, str]]
) -> list[Scrub]:
    """The purges of the `operands` of one namespace, each (agent, user_id, session_id,
    memory_key, content hash) with the empty string for the operands stored with no hash
    (`redaction_lineage.operands_gone`): one delete for each run of them that fits one
    bound parameter (`ch_params.chunks`), which the operands of a page of keys do as a
    rule."""
    return [
        Scrub(
            "loom.derived_facts",
            _FACTS_PURGE,
            "org = {org:String} AND namespace = {ns:String} "
            "AND (agent, user_id, session_id, memory_key, content_sha256) "
            "IN {operands:Array(Tuple(String, String, String, String, String))}",
            {"org": org, "ns": namespace, "operands": some},
        )
        for some in ch_params.chunks(sorted(set(operands)))
    ]


async def purge_operand_page(
    org: str,
    namespace: str,
    operands: Sequence[tuple[str, str, str, str, str]],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Delete the `operands` of one namespace (`operand_page_scrubs`); returns how many
    the counts found. A count reads sequentially, as a decision read, and decides whether
    its delete runs, as in `purge_derived_facts`, so a second call for the same operands
    sends none."""
    scrubs = operand_page_scrubs(org, namespace, operands)
    with sequential_reads(), decision_reads():
        counts = await run_scrubs(scrubs, apply=True, ch=ch)
    return counts.get("loom.derived_facts", 0)


class Below(NamedTuple):
    """A version at or below a key's pin, the pin apart: the name it is stored under, its
    memory id, its content hash, a placeholder for a version stored with none, and
    whether a redaction or the scrub has stamped it."""

    namespace: str
    version: int
    memory_id: str
    content_sha256: str
    stamped: bool


class Pin(NamedTuple):
    """A pin of a key: a version an `anonymize` expiry wrote on it, the newest under the
    name it is stored under, with that name and the row's memory id, type and tags; the
    versions `below` it that were read, oldest first, under its own name and, where a
    move left the key's other name, under that name too; `held`, the versions the scrub
    clears beside their marker, each a (stored name, version): a shell or a copy of one
    at or below the pin that holds a column a redaction clears (`_HOLDS_CLEARED`), and a
    copy above the pin that holds in those columns what the pin row holds; `changed`, how
    many copies above the pin hold something else there, which their writers stored
    after the expiry and the scrub leaves as written; `cut`, whether the read left out a
    version of the key that may owe a stamp (`HISTORY_ROWS`); and `apart`, whether the
    key's other name stores a row of its own, so that no version under that name is
    below this pin (`_governing`)."""

    namespace: str
    agent: str
    user_id: str
    session_id: str
    memory_key: str
    version: int
    memory_id: str
    memory_type: str
    tags: tuple[str, ...]
    below: tuple[Below, ...]
    held: tuple[tuple[str, int], ...]
    changed: int
    cut: bool
    apart: bool

    @property
    def key(self) -> OperandKey:
        return (self.agent, self.user_id, self.session_id, self.memory_key)

    def owed(self) -> list[tuple[str, int]]:
        """The versions read that the scrub has yet to stamp, each a (stored name,
        version), lowest version first: those below the pin that no stamp names, and the
        `held` ones. The pin's own row, when it is held, comes last, and not at all while
        the key is `cut`: a copy above the pin is held by what the pin row holds, so the
        pin row is cleared only by a statement that names every held copy above it, which
        any leading run of these rows that reaches the pin row does."""
        pinned = (self.namespace, self.version)
        unstamped = {(b.namespace, b.version) for b in self.below if not b.stamped}
        rest = sorted((unstamped | set(self.held)) - {pinned}, key=lambda at: (at[1], at[0]))
        return [*rest, pinned] if pinned in self.held and not self.cut else rest


async def anonymized_namespace(
    after: tuple[str, str], *, since: int, full: bool, ch: _CHClient | None = None
) -> tuple[str, str] | None:
    """The first (org, namespace) after `after`, in the table's order, that holds a row a
    lap of the scrub below anonymized versions starts from: one stamped after `since`
    (epoch seconds), or with `full` one an `anonymize` expiry wrote (`_SHELL`), whenever
    it was stamped; None past the last. `loom.memory_versions` sorts by them, so the read
    starts at the granule the bound is in, and tests the stamp before it reads any other
    column of a row. A decision read: an answer of None ends the lap."""
    # The stamp of `_SHELL` is the PREWHERE's own test.
    rule = (
        "content_sha256 = {shell:String}"
        if full
        else "redacted_at > fromUnixTimestamp({since:UInt32})"
    )
    with sequential_reads(), decision_reads():
        row = await (ch or _default_client()).query_one(
            "SELECT org, namespace FROM loom.memory_versions "
            f"PREWHERE redacted_at IS NOT NULL AND {rule} "
            "WHERE org > {org:String} OR (org = {org:String} AND namespace > {ns:String}) "
            "ORDER BY org, namespace LIMIT 1",
            params={"org": after[0], "ns": after[1], "since": since, "shell": ANONYMIZED_SHA},
        )
    return (str(row["org"]), str(row["namespace"])) if row else None


async def anonymized_candidates(
    org: str,
    namespace: str,
    after: OperandKey,
    *,
    since: int,
    full: bool,
    ch: _CHClient | None = None,
) -> list[OperandKey]:
    """The next `OPERAND_PAGE` keys of `namespace` after `after`, in key order, that a
    lap of the scrub below anonymized versions takes. Each holds, under either of its
    names (`naming.key_names`), a version an `anonymize` expiry wrote or a copy of one
    (`_SHELL`) and a row stamped after `since` (epoch seconds): a shell written since,
    or a version a redaction or the scrub stamped since. A key held under both names is
    taken under the one that stores its newest stamp, the later name when both store it,
    which is a name the lap stops at (`anonymized_namespace`). With `full`, a key is
    taken under each name that holds such a shell, for a row stamped after `since` and
    also for a version no stamp names below its newest shell, under either name,
    whenever that shell was stamped, and for a shell under `namespace` that an expiry
    stamped and that still holds a column a redaction clears (`_HOLDING_SHELL`), which
    a lap that went past its key left. That last rule is a read of its own, joined to
    the first: it tests the stamp and the hash of each row and reads the cleared columns
    of the shells alone, where one read would read them of every row. Whether a key
    holds a pin is read by `history_of_keys`. The versions are read by (org, namespace),
    the prefix of the sort key, under both names and from the agent `after` names on:
    without `full` the stamped rows alone past the stamp column, with it every row in
    the columns named. No row bound: a full lap reads a whole namespace. The read runs
    under `SCRUB_READ_MEMORY` and spills its groups to disk past `_CANDIDATES_SPILL`, so
    a namespace of any number of keys is grouped inside the bound. In-order aggregation
    is not asked for: its plan keeps the sort that follows the grouping, so the read
    would still read every row. A decision read: a page shorter than `OPERAND_PAGE` ends
    the namespace."""
    key = "agent, user_id, session_id, memory_key"
    newer = "max(redacted_at) > fromUnixTimestamp({since:UInt32})"
    here = "namespace = {ns:String}"
    page = f"ORDER BY {key} LIMIT {{lim:UInt32}}"
    if full:
        # The lowest version no stamp names, the highest number with none: an aggregate
        # over no row would answer 0, below every version.
        unstamped = "min(if(redacted_at IS NULL, version, 18446744073709551615))"
        rows = f"WHERE {_KEYS_AFTER}"
        taken = (
            f"maxIf(version, {_SHELL} AND {here}) > 0 "
            f"AND (ifNull({newer}, 0) OR {unstamped} < maxIf(version, {_SHELL}))"
        )
    else:
        # The name that stores the key's newest stamp: the stamp of one key is one time
        # under both names, and the later name then takes the key, once.
        latest = "argMax(namespace, (assumeNotNull(redacted_at), namespace))"
        rows = f"PREWHERE redacted_at IS NOT NULL WHERE {_KEYS_AFTER}"
        taken = (
            f"countIf(content_sha256 = {{shell:String}}) > 0 AND {newer} "
            f"AND {latest} = {{ns:String}}"
        )
    bounds = statement_ceilings(
        max_memory_usage=SCRUB_READ_MEMORY, max_bytes_before_external_group_by=_CANDIDATES_SPILL
    )
    select = f"SELECT {key} FROM loom.memory_versions {rows} GROUP BY {key} HAVING {taken} {page}"
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "nss": naming.key_names(namespace),
        "a": after[0],
        "u": after[1],
        "s": after[2],
        "k": after[3],
        "since": since,
        "shell": ANONYMIZED_SHA,
        "lim": OPERAND_PAGE,
    }
    if full:
        holding = (
            f"SELECT {key} FROM loom.memory_versions PREWHERE {_SHELL} "
            f"WHERE {_KEYS_AFTER} AND {here} AND {_EXPIRY_STAMPED} AND {_HOLDS_CLEARED} "
            f"GROUP BY {key} {page}"
        )
        select = f"SELECT {key} FROM (({select}) UNION ALL ({holding})) GROUP BY {key} {page}"
        params["anonymized"] = ANONYMIZED_REASON
    with sequential_reads(), decision_reads(), bounds:
        found = await (ch or _default_client()).query_all(select, params=params)
    return [
        (str(r["agent"]), str(r["user_id"]), str(r["session_id"]), str(r["memory_key"]))
        for r in found
    ]


async def history_of_keys(
    org: str, namespace: str, keys: Sequence[OperandKey], *, ch: _CHClient | None = None
) -> list[Pin]:
    """The pins of `keys`, in key order, each with what the scrub below it reads (`Pin`),
    under both names the keys of `namespace` are held under (`naming.key_names`). Under
    one stored name, the version an expiry wrote is one that holds the hash of the value
    an `anonymize` expiry writes and a stamp, and whose previous version under that name
    carries `on_expire = 'anonymize'` and an `expires_at` no later than that stamp,
    whatever reason it stores now. A copy of such a version above other text is none,
    since the version before it carries no such timer, and neither is a row that holds
    the shell's hash with no expired timer below it. A key's pin is the newest such
    version under either name. Every version of the key at or below it under the pin's
    name is below it, and so is every such version under the key's other name when a
    write moved the key from that name to the pin's (`_moved_names`). Where the other
    name stores a row of its own instead, its versions are below that name's own pin
    alone, a second pin of the key when it holds one (`_governing`). A copy of a shell
    above the pin is read under the pin's name, and under the other name when that name
    is the pin's to govern.

    Three statements for each run of keys that fits one bound parameter, which a page of
    keys does as a rule, none reading a value. The first finds the pins under each name
    (`_stored_pins`) and holds a row for each shell of the keys, whatever versions lie
    between them. The second says which other names a move left. The third reads the
    versions (`_pinned_versions`) and answers `HISTORY_ROWS` of them at most: the pin
    rows first, then the versions that still owe a stamp, lowest version first in key
    order, then the stamped ones. A run that holds more is read in part: the key whose
    version that owes a stamp is the first left out, and each key after it, is `cut`.
    All run under `SCRUB_READ_MEMORY`. Decision reads: what they answer is scrubbed."""
    ch = ch or _default_client()
    names = naming.key_names(namespace)
    found: list[Pin] = []
    bounds = statement_ceilings(max_memory_usage=SCRUB_READ_MEMORY)
    with sequential_reads(), decision_reads(), bounds:
        for some in ch_params.chunks(sorted(set(keys))):
            stored = await _stored_pins(ch, org, names, some)
            moved: dict[_StoredKey, bool] = {}
            for run in ch_params.chunks(stored):
                moved |= await _moved_names(ch, org, run)
            pins, taken, apart = _governing(stored, moved)
            for run in ch_params.chunks(pins):
                rows = await _pinned_versions(ch, org, names, run, taken)
                left_out = rows[HISTORY_ROWS] if len(rows) > HISTORY_ROWS else None
                cut = _key_of(left_out) if left_out is not None and left_out["owed"] else None
                found += _pins(rows[:HISTORY_ROWS], cut, apart)
    return sorted(found, key=lambda pin: (pin.key, pin.namespace))


# A key under one of its stored names, and a version of one.
_StoredKey = tuple[str, str, str, str, str]
_StoredVersion = tuple[str, str, str, str, str, int]


def _key_of(row: Mapping[str, Any]) -> OperandKey:
    return (
        str(row["agent"]),
        str(row["user_id"]),
        str(row["session_id"]),
        str(row["memory_key"]),
    )


async def _stored_pins(
    ch: _CHClient, org: str, names: Sequence[str], keys: Sequence[OperandKey]
) -> list[_StoredVersion]:
    """For each of `keys` under each of `names` that holds one, the newest version an
    `anonymize` expiry wrote on the key under that name, in stored key order. Each row of
    the keys is joined to the first shell above it under its stored name (`_SHELL`), and
    the rows are grouped by that shell, which keeps the newest row below each: the version
    an expiry wrote is one whose row below carries the timer that ran out. The join holds
    the shells alone and the groups one row a shell, so neither grows with the versions
    between two shells."""
    joined = " AND ".join(f"v.{column} = s.{column}" for column in _STORED_KEY.split(", "))
    rows = await ch.query_all(
        f"""
        SELECT {_STORED_KEY}, max(shell) AS pin
        FROM (
            SELECT {_STORED_KEY}, s.version AS shell, any(s.stamped) AS stamped,
                   argMax((on_expire, expires_at), v.version) AS before
            FROM loom.memory_versions AS v
            ASOF INNER JOIN (
                SELECT {_STORED_KEY}, version, assumeNotNull(redacted_at) AS stamped
                FROM loom.memory_versions
                PREWHERE {_SHELL}
                WHERE {_OF_KEYS}
            ) AS s ON {joined} AND v.version < s.version
            WHERE {_OF_KEYS}
            GROUP BY {_STORED_KEY}, shell
        )
        WHERE before.1 = 'anonymize' AND ifNull(before.2 <= stamped, 0)
        GROUP BY {_STORED_KEY}
        """,
        params={"org": org, "nss": list(names), "keys": list(keys), "shell": ANONYMIZED_SHA},
    )
    return sorted((str(r["namespace"]), *_key_of(r), int(r["pin"])) for r in rows)


async def _moved_names(
    ch: _CHClient, org: str, pins: Sequence[_StoredVersion]
) -> dict[_StoredKey, bool]:
    """For each of `pins` whose key holds a version no higher than the pin under its
    other name (`naming.other_key_name`), by the pin's stored key: whether the newest
    such version is the tombstone a write that moved the key to the pin's name left
    (`labels.left_by_a_move`), so the versions under the other name are the earlier ones
    of the pinned memory. Any other newest version is a row of its own at the key, as a
    person's kept version and the shared row beside it are, with a timer of its own or
    none. One aggregate a stored key: the read does not grow with the versions of a
    key."""
    others = [(naming.other_key_name(name), *key) for name, *key, _pin in pins]
    rows = await ch.query_all(
        f"""
        SELECT {_STORED_KEY},
               argMax(tombstoned_at IS NOT NULL AND source_trace = {{moved:String}},
                      version) AS moved
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND ({_STORED_KEY}) IN {{others:Array({_STORED_KEYS})}}
          AND version <= arrayElement({{below:Array(UInt64)}},
                  indexOf({{others:Array({_STORED_KEYS})}}, ({_STORED_KEY})))
        GROUP BY {_STORED_KEY}
        """,
        params={
            "org": org,
            "others": others,
            "below": [pin[-1] for pin in pins],
            "moved": SUPERSEDED_TRACE,
        },
    )
    return {
        (naming.other_key_name(str(r["namespace"])), *_key_of(r)): bool(r["moved"]) for r in rows
    }


def _governing(
    stored: Sequence[_StoredVersion], moved: Mapping[_StoredKey, bool]
) -> tuple[list[_StoredVersion], list[_StoredKey], set[_StoredKey]]:
    """The pins that each govern a stored name of their key, among `stored`, the pins
    under each name (`_stored_pins`), by what `moved` says of a pin's other name
    (`_moved_names`). A key's newest pin governs its own name. It governs the other name
    too when a move left that name, whose own pin, a lower one, then governs nothing,
    and when that name holds no version at or below the pin, so that a copy of the shell
    a later move wrote there is read with the pin: the other name's stored key is then
    among the second answer. When the other name stores a row of its own at or below
    the newest pin, that name is governed by its own pin, if it holds one, and the
    stored key of each such pin is in the third answer: no version under its other name
    is below it."""
    held: dict[OperandKey, list[tuple[int, str]]] = {}
    for name, agent, user_id, session_id, memory_key, pin in stored:
        held.setdefault((agent, user_id, session_id, memory_key), []).append((pin, name))
    pins: list[_StoredVersion] = []
    taken: list[_StoredKey] = []
    apart: set[_StoredKey] = set()
    for key, under in sorted(held.items()):
        pin, name = max(under)
        pins.append((name, *key, pin))
        if moved.get((name, *key)) is not False:
            taken.append((naming.other_key_name(name), *key))
            continue
        apart.add((name, *key))
        for lower, other in under:
            if other != name:
                pins.append((other, *key, lower))
                apart.add((other, *key))
    return pins, taken, apart


async def _pinned_versions(
    ch: _CHClient,
    org: str,
    names: Sequence[str],
    pins: Sequence[_StoredVersion],
    taken: Sequence[_StoredKey],
) -> list[dict[str, Any]]:
    """The versions at or below each of `pins`, and the copies of a shell above a pin
    that still hold a column a redaction clears, under the stored name the pin governs:
    its own, and for a stored key of `taken` the pin under the key's other name, the
    two names being `names`. A version under a name no pin governs is not read. Each row
    says whether it is `held`, a row the scrub clears beside its marker, or `changed`, a
    copy above the pin that holds in those columns something the pin row does not: one
    hash of the columns on the row is compared with the pin row's
    (`_BESIDE_MARKER_HASH`), in the statement, so no stored text is bound or read. One
    row more than `HISTORY_ROWS` at most, the pin rows first, then the rows that owe a
    stamp (`owed`), lowest version first in key order, then the rest: the sort keeps
    that many rows, whatever the keys hold."""
    other = "arrayElement({nss:Array(String)}, 3 - indexOf({nss:Array(String)}, namespace))"
    keys = {pin[1:5] for pin in pins}
    return await ch.query_all(
        f"""
        SELECT namespace, agent, user_id, session_id, memory_key, version,
               toString(memory_id) AS memory_id, toStringCutToZero(content_sha256) AS sha,
               stamped, memory_type, tags, pin, pin_namespace,
               holds AND (version <= pin OR beside = pin_beside) AS held,
               holds AND version > pin AND beside != pin_beside AS changed,
               NOT stamped OR held AS owed
        FROM (
            SELECT {_STORED_KEY}, version, memory_id, content_sha256, memory_type, tags,
                   redacted_at IS NOT NULL AS stamped, {_HOLDING_SHELL} AS holds,
                   {_BESIDE_MARKER_HASH} AS beside,
                   if(({_STORED_KEY}) IN {{taken:Array({_STORED_KEYS})}}, {other}, namespace)
                       AS pin_namespace
            FROM loom.memory_versions
            WHERE {_OF_KEYS}
        ) AS v
        INNER JOIN (
            SELECT namespace AS pin_namespace, agent, user_id, session_id, memory_key,
                   version AS pin, {_BESIDE_MARKER_HASH} AS pin_beside
            FROM loom.memory_versions
            WHERE org = {{org:String}} AND ({_STORED_KEY}, version)
                  IN {{pins:Array(Tuple(String, String, String, String, String, UInt64))}}
            LIMIT 1 BY namespace, agent, user_id, session_id, memory_key
        ) AS p USING (pin_namespace, agent, user_id, session_id, memory_key)
        WHERE version <= pin OR holds
        ORDER BY namespace = pin_namespace AND version = pin DESC, owed DESC,
                 agent, user_id, session_id, memory_key, version, namespace
        LIMIT {{lim:UInt32}}
        """,
        params={
            "org": org,
            "nss": list(names),
            "keys": sorted(keys),
            "pins": list(pins),
            "taken": [stored for stored in taken if stored[1:] in keys],
            "anonymized": ANONYMIZED_REASON,
            "shell": ANONYMIZED_SHA,
            "lim": HISTORY_ROWS + 1,
        },
    )


def _pins(
    rows: Sequence[Mapping[str, Any]], cut: OperandKey | None, apart: Collection[_StoredKey] = ()
) -> list[Pin]:
    """The `Pin` of each pin in `rows`, the rows `_pinned_versions` reads, in the order of
    their stored keys; `cut` is the key of the first version that owes a stamp and was
    left out of them, which marks that key and each key after it, and `apart` holds the
    stored keys of the pins that govern no version under their other name (`_governing`).
    A version read twice, as two parts can hold it until they merge, counts once: stamped
    only when each copy read is, and `held` or `changed` when one is, so a copy that
    still holds its text or a cleared column leaves the version owed. A pin whose row is
    not among the rows is left out."""
    by_pin: dict[tuple[OperandKey, str], dict[tuple[str, int], Mapping[str, Any]]] = {}
    for r in rows:
        versions = by_pin.setdefault((_key_of(r), str(r["pin_namespace"])), {})
        at = (str(r["namespace"]), int(r["version"]))
        seen = versions.get(at)
        versions[at] = (
            r
            if seen is None
            else {
                **seen,
                "stamped": seen["stamped"] and r["stamped"],
                "held": seen["held"] or r["held"],
                "changed": seen["changed"] or r["changed"],
            }
        )
    pins = []
    for (key, home), versions in sorted(by_pin.items()):
        pinned = (home, int(next(iter(versions.values()))["pin"]))
        top = versions.get(pinned)
        if top is None:
            continue
        ordered = sorted(versions.items(), key=lambda held: (held[0][1], held[0][0]))
        pins.append(
            Pin(
                home,
                *key,
                version=pinned[1],
                memory_id=str(top["memory_id"]),
                memory_type=str(top["memory_type"]),
                tags=tuple(str(tag) for tag in top["tags"]),
                below=tuple(
                    Below(name, v, str(r["memory_id"]), str(r["sha"]), bool(r["stamped"]))
                    for (name, v), r in ordered
                    if v <= pinned[1] and (name, v) != pinned
                ),
                held=tuple(at for at, r in ordered if r["held"]),
                changed=sum(1 for _at, r in ordered if r["changed"]),
                cut=cut is not None and key >= cut,
                apart=(home, *key) in apart,
            )
        )
    return pins


async def set_chunk_reach(
    org: str,
    namespace: str,
    owners: Collection[tuple[str, str, str]],
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str, str], int]:
    """`set_chunk_count` for each of `owners`, an (agent, user_id, memory key) each, that
    holds a `memory.set` chunk row, retired ones included; an owner with none is absent.
    One statement for each run of owners that fits one bound parameter, which those of a
    page of keys do as a rule, bound to the chunk sessions of the keys
    (`set_chunk_session_id`), a prefix of the table's sort key after (org, namespace). A
    decision read: an owner it leaves out keeps its chunks."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = []
    with sequential_reads(), decision_reads():
        for some in ch_params.chunks_multi(sorted(set(owners)), widths=_owned_width):
            rows += await ch.query_all(
                "SELECT agent, user_id, parent_memory_key AS memory_key, "
                "max(chunk_index) + 1 AS n FROM loom.memory_chunks "
                f"WHERE {_SET_CHUNKS} GROUP BY agent, user_id, parent_memory_key",
                params=_set_chunk_params(org, namespace, some),
            )
    return {(str(r["agent"]), str(r["user_id"]), str(r["memory_key"])): int(r["n"]) for r in rows}


def _owned_width(owner: tuple[str, str, str]) -> tuple[int]:
    """What `owner` adds to the widest parameter of `_SET_CHUNKS`, `owned`."""
    return (ch_params.rendered_width((*owner, set_chunk_session_id(owner[2]))),)


def _set_chunk_params(
    org: str, namespace: str, owners: Collection[tuple[str, str, str]]
) -> dict[str, Any]:
    owned = sorted({(a, u, k, set_chunk_session_id(k)) for a, u, k in owners})
    sessions = sorted({session for _a, _u, _k, session in owned})
    return {"org": org, "ns": namespace, "sessions": sessions, "owned": owned}


async def live_key_sessions(
    org: str,
    namespaces: Sequence[str],
    owners: Collection[tuple[str, str, str]],
    *,
    ch: _CHClient | None = None,
) -> list[IdentityKey]:
    """The identity key of each live head that is not redacted and is stored under one of
    `namespaces` at one of `owners`, an (agent, user_id, memory key) each, in any session:
    the heads that write the owner's `memory.set` chunks, which one chunk session holds
    for every session of the agent and user. The owners are bound a slice that fits one
    parameter at a time (`query_all_sliced`). A decision read: the chunks of a head it
    leaves out are deleted."""
    with sequential_reads(), decision_reads():
        rows = await query_all_sliced(
            ch or _default_client(),
            "SELECT namespace, agent, user_id, session_id, memory_key FROM loom.memory FINAL "
            "WHERE org = {org:String} AND namespace IN {nss:Array(String)} "
            "AND (agent, user_id, memory_key) IN {owners:Array(Tuple(String, String, String))} "
            "AND tombstoned_at IS NULL AND redacted_at IS NULL",
            {"org": org, "nss": sorted(namespaces), "owners": sorted(set(owners))},
            "owners",
        )
    return [
        (
            org,
            str(r["namespace"]),
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            str(r["memory_key"]),
        )
        for r in rows
    ]


def set_chunk_scrub(
    org: str,
    namespace: str,
    owners: Collection[tuple[str, str, str]],
    kept: Collection[tuple[str, str, str, str]],
) -> Scrub:
    """The purge of the `memory.set` chunk rows of `owners`, an (agent, user_id, memory
    key) each, less those whose (agent, user_id, memory key, content hash) is in `kept`:
    the chunks a live head of the owner still writes. Only the rows of the keys' chunk
    sessions are named, so a chunk of a captured turn that lists the key as its parent
    stays. `run_scrubs` follows the delete with a purge request for the chunk index."""
    return Scrub(
        "loom.memory_chunks",
        CHUNKS_PURGE,
        f"{_SET_CHUNKS} AND (agent, user_id, parent_memory_key, toString(content_sha256)) "
        "NOT IN {kept:Array(Tuple(String, String, String, String))}",
        {**_set_chunk_params(org, namespace, owners), "kept": sorted(set(kept))},
    )


def set_chunk_scrubs(
    org: str, namespace: str, kept: Mapping[tuple[str, str, str], Collection[str]]
) -> list[Scrub]:
    """`set_chunk_scrub` for the owners `kept` names, each with the chunk hashes its live
    heads still write: one purge for each run of owners whose kept hashes fit one bound
    parameter (`ch_params.chunks_multi`), which those of a page of keys do as a rule."""

    def widths(owner: tuple[str, str, str]) -> tuple[int, int]:
        hashes = sum(ch_params.rendered_width((*owner, sha)) for sha in kept[owner])
        return ch_params.rendered_width((*owner, set_chunk_session_id(owner[2]))), hashes

    return [
        set_chunk_scrub(
            org, namespace, some, [(*owner, sha) for owner in some for sha in kept[owner]]
        )
        for some in ch_params.chunks_multi(sorted(kept), widths=widths)
    ]


def code_answer_scrubs(org: str, names: Sequence[str], keys: Collection[str]) -> list[Scrub]:
    """The purges of every cached code.ask answer of the org whose memory excerpts held
    one of `keys` of the namespace stored under `names` (`naming.key_names`), its
    tombstone versions included: a lightweight delete for each run of keys that fits one
    bound parameter, which those of a page do as a rule, each sent only when its count
    finds an answer (`run_scrubs`). An answer reads its excerpts from one memory
    namespace, which it names (`memory_namespace`), so an answer that quotes a key of
    the same name in another namespace is left, which a `memory.redact` of the key
    deletes too (`delete_code_answers_by_key`)."""
    return [
        Scrub(
            "loom.code_answers",
            _CODE_ANSWERS_PURGE,
            "org = {org:String} AND memory_namespace IN {nss:Array(String)} "
            "AND hasAny(memory_keys, {keys:Array(String)})",
            {"org": org, "nss": list(names), "keys": some},
        )
        for some in ch_params.chunks(sorted(set(keys)))
    ]


# A version by (org, namespace, agent, user_id, session_id, memory_key, version).
VersionKey = tuple[str, str, str, str, str, str, int]


def one_stamp(rows: Sequence[VersionKey]) -> list[VersionKey]:
    """The first of `rows`, in order, that one statement of `stamp_history` names: as
    many as its URL carries (`ch_params.URL_PARAM_BYTES`)."""
    cut = ch_params.chunks_multi(
        rows, widths=lambda row: (ch_params.url_width(row),), limit=ch_params.URL_PARAM_BYTES
    )
    return next(cut, [])


def history_stamps(rows: Collection[VersionKey], when: datetime) -> list[Scrub]:
    """The statements of `stamp_history`, in the order it sends them: for `loom.memory`
    and then for `loom.memory_versions`, one for each run of `rows` a statement's URL
    carries. Each is the rewrite of a redaction (`_MEMORY_SCRUB`, `_VERSIONS_SCRUB`) over
    the rows it names that the scrub still owes (`_HISTORY_OWED`), stamped with `when`
    and the history reason, bare (`_MARK_HISTORY`). Only a row `rows` names is
    rewritten: a copy of a shell that its writer changed (`Pin.changed`) is named by no
    caller and stays as written."""
    named = list(
        ch_params.one_of_by_statement(_VERSION_KEY, sorted(set(rows)), "rows", of=_VERSION_KEYS)
    )
    stamp = {
        "ts": when,
        "history": ANONYMIZED_HISTORY_REASON,
        "anonymized": ANONYMIZED_REASON,
        "shell": ANONYMIZED_SHA,
    }
    return [
        Scrub(table, update + _MARK_HISTORY, f"({these}) AND {_HISTORY_OWED}", {**bound, **stamp})
        for table, update in (
            ("loom.memory", _MEMORY_SCRUB),
            ("loom.memory_versions", _VERSIONS_SCRUB),
        )
        for these, bound in named
    ]


async def stamp_history(
    rows: Collection[VersionKey], when: datetime, *, ch: _CHClient | None = None
) -> dict[str, int]:
    """Scrub the versions `rows` names that the scrub below an anonymized version still
    owes, in `loom.memory` and then in `loom.memory_versions`, whose stamp marks the
    scrub as made (`history_stamps`). A row an `anonymize` expiry stamped that still
    holds a column a redaction clears is cleared too and keeps its own time and reason.
    Each version keeps its content hash. One mutation a table for each run of rows a
    statement's URL carries (`one_stamp` cuts a list to one run), sent only when its
    count, a sequential decision read, finds a row, so a second call for the same rows
    sends none. Returns the rows each table's counts found."""
    ch = ch or _default_client()
    orgs = sorted({row[0] for row in rows})
    counts = {"loom.memory": 0, "loom.memory_versions": 0}
    for scrub in history_stamps(rows, when):
        with sequential_reads(), decision_reads():
            found = await ch.query_one(scrub.count_sql(), params=scrub.params) or {}
        if n := int(found.get("n") or 0):
            await mutate_org(orgs, scrub.update_sql(), params=scrub.params, client=ch)
            counts[scrub.table] += n
    return counts


class SharedCopy(NamedTuple):
    """A loom.shared version promoted from the redacted key: its key and version, the
    key's next shared version from any source (0 when it is the newest), and its stored
    value."""

    memory_key: str
    version: int
    next_shared_version: int
    value: str


async def shared_copies(
    org: str, namespace: str, source: str, *, ch: _CHClient | None = None
) -> list[SharedCopy]:
    """Every shared version promoted from `source` (a `promotion_source`), live, demoted
    or superseded, from loom.shared and from the history of shared copies
    (loom.shared_versions), which keeps a version a merge of loom.shared has folded
    away. One row a (key, version): where the two tables differ, the value that is not
    the scrubbed one, so a copy scrubbed in one table alone is still matched by its
    text. Read sequentially: a promotion another replica just wrote must be seen."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT memory_key, version, value, next_shared_version FROM (
            SELECT memory_key, version, value, promoted_from,
                   leadInFrame(version, 1, toUInt64(0)) OVER (
                       PARTITION BY memory_key ORDER BY version
                       ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
                   ) AS next_shared_version
            FROM (
                -- one row per version: a duplicate insert would make the lead the row's
                -- own version
                SELECT memory_key, version,
                       argMax(value, value != {redacted:String}) AS value,
                       any(promoted_from) AS promoted_from
                FROM (
                    SELECT memory_key, version, value, promoted_from
                    FROM loom.shared
                    WHERE org = {org:String} AND namespace = {ns:String}
                    UNION ALL
                    SELECT memory_key, version, value, promoted_from
                    FROM loom.shared_versions
                    WHERE org = {org:String} AND namespace = {ns:String}
                )
                WHERE memory_key IN (
                    SELECT memory_key FROM loom.shared
                    WHERE org = {org:String} AND namespace = {ns:String}
                      AND has(promoted_from, {src:String})
                    UNION ALL
                    SELECT memory_key FROM loom.shared_versions
                    WHERE org = {org:String} AND namespace = {ns:String}
                      AND has(promoted_from, {src:String})
                )
                GROUP BY memory_key, version
            )
        )
        WHERE has(promoted_from, {src:String})
        """
        + _SEQUENTIAL,
        params={"org": org, "ns": namespace, "src": source, "redacted": REDACTED_VALUE},
    )
    return [
        SharedCopy(r["memory_key"], int(r["version"]), int(r["next_shared_version"]), r["value"])
        for r in rows
    ]


async def scrub_shared_copies(
    org: str,
    namespace: str,
    source: str,
    copies: Sequence[SharedCopy],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Purge the shared search rows under the `copies`' keys, then scrub the copies'
    values. A key's rows go below the next shared version after its last copy, or all of
    them when that copy is the newest: a promotion writes its vector at the copy's
    version, a demote and the embedding worker above it, and the rows below are older
    shared versions it replaced, which `FINAL` would serve once the copy's rows are gone.
    The counts that decide whether a statement runs read sequentially, so they see a
    vector another replica just wrote, such as the embedding worker's for a copy's stub."""
    # Each key's last copy decides its bound.
    bounds = {c.memory_key: c.next_shared_version for c in sorted(copies, key=lambda c: c.version)}
    ns_params = {"org": org, "ns": namespace}
    copies_where = (
        "org = {org:String} AND namespace = {ns:String} "
        "AND has(promoted_from, {src:String}) "
        "AND (memory_key, version) IN {pairs:Array(Tuple(String, UInt64))} "
        "AND value != {redacted:String}"
    )
    copies_params = {
        **ns_params,
        "src": source,
        "pairs": sorted({(c.memory_key, c.version) for c in copies}),
        "redacted": REDACTED_VALUE,
    }
    scrubs = [
        Scrub(
            "loom.memory_embeddings",
            _EMBEDDINGS_PURGE,
            "org = {org:String} AND namespace = {ns:String} AND agent = {a:String} "
            "AND user_id = '-' AND session_id = '-' AND scope = 'shared' "
            "AND memory_key IN {keys:Array(String)} "
            "AND arrayExists(b -> b.1 = memory_key AND (b.2 = 0 OR version < b.2), "
            "{bounds:Array(Tuple(String, UInt64))})",
            {
                **ns_params,
                "a": SHARED_AGENT,
                "keys": sorted(bounds),
                "bounds": sorted(bounds.items()),
            },
        ),
        Scrub("loom.shared", _SHARED_SCRUB, copies_where, copies_params),
        Scrub("loom.shared_versions", _SHARED_VERSIONS_SCRUB, copies_where, copies_params),
    ]
    with sequential_reads():
        await run_scrubs(scrubs, apply=True, ch=ch)


async def redacted_since(after: datetime, *, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """The versions a redaction scrubbed in ClickHouse after `after`: (org, memory_id,
    version, redaction_reason), oldest redaction first. A version an `anonymize` expiry
    stamped is listed only where a redaction scrubbed its value. A scan of the history
    mirror, for `loom reconcile` after a Postgres restore."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        "SELECT org, toString(memory_id) AS memory_id, version, redaction_reason "
        "FROM loom.memory_versions WHERE redacted_at > {after:DateTime} "
        f"AND NOT ({_EXPIRY_STAMPED} AND value != {{redacted:String}}) "
        "ORDER BY redacted_at, org, memory_id, version",
        params={
            "after": after.replace(microsecond=0),
            "anonymized": ANONYMIZED_REASON,
            "redacted": REDACTED_VALUE,
        },
    )
    return [dict(r) for r in rows]


__all__ = [
    "CHUNKS_PURGE",
    "HISTORY_ROWS",
    "OPERAND_PAGE",
    "REDACTED_VALUE",
    "SCRUB_READ_MEMORY",
    "Below",
    "Pin",
    "RedactedOperands",
    "Scrub",
    "SharedCopy",
    "VersionKey",
    "anonymized_candidates",
    "anonymized_namespace",
    "code_answer_scrubs",
    "derived_fact_scrub",
    "history_of_keys",
    "history_stamps",
    "key_derivative_scrubs",
    "key_versions",
    "kind_record_scrubs",
    "kind_records",
    "live_key_sessions",
    "next_operand_namespace",
    "one_stamp",
    "operand_page_scrubs",
    "purge_kind_records",
    "set_chunk_count",
    "profile_keys_built_from",
    "purge_derived_facts",
    "purge_operand_page",
    "redacted_operand_keys",
    "redact_versions",
    "redacted_since",
    "run_scrubs",
    "scrub_shared_copies",
    "set_chunk_reach",
    "set_chunk_scrub",
    "set_chunk_scrubs",
    "shared_copies",
    "stamp_history",
]
