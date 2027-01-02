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
    again, and so is a promotion of the scrubbed value as a key's own text, whose search
    row holds nothing else and stays. Writes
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

`scrub_beside_value` clears on one version what the scrub clears beside its value and
keeps the value: `loom restore-carry apply` runs it on a restored copy whose head is a
version the store redacted while the store's own head serves the same value, as a
redaction leaves the live head, and only the part, quotes or terms, that differs from what
the store's head holds. The key's search rows serve that value and keep it; the terms
they copy from the head are re-emitted empty when the head's are cleared.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, NamedTuple
from uuid import UUID

from server.core import ch_params, label_scope, pg
from server.core.ch import decision_reads, mutate_org, sequential_reads
from server.core.ch_params import has_one_of
from server.core.hashing import hash_text
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.core.vectors.index import state as index_state
from server.memory.domain.decision_schema import SCHEMA_NAME as DECISION_SCHEMA
from server.memory.domain.delete_marks import (
    RESTORE_CARRY_TRACE,
    TRACE_BODY_SQL,
    restore_carry_copied,
)
from server.memory.domain.embed_text import embedding_texts
from server.memory.domain.excerpt import EXCERPT_LIMIT, cut_openings
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.memory.domain.record_kinds import SET_ASIDE_NOTE
from server.memory.domain.redaction_lineage import (
    REDACTED_SHA256,
    REDACTED_VALUE,
    OperandKey,
    RecordStamp,
    Version,
    is_content_hash,
    later_copies,
)
from server.memory.domain.search_types import SHARED_AGENT
from server.memory.domain.set_chunk_session import set_chunk_session_id
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX, MEMORY_INDEX
from server.memory.store import pg_memory, pg_records
from server.memory.store.rows import MEMORY_PERSISTED_COLS, IdentityKey, stored_value_text
from server.memory.store.sql import _SEQUENTIAL

# The tags a scrub keeps: every one but a set-aside note, free text a person wrote.
_WITHOUT_NOTE = f"arrayFilter(t -> NOT startsWith(t, '{SET_ASIDE_NOTE}'), tags)"
_NOTE_DROPPED = f"tags = {_WITHOUT_NOTE}"
# Each rewrite is spelled out per table, so the mutation inventory test sees it.
_MEMORY_SCRUB = f"""ALTER TABLE loom.memory UPDATE
    value = '"[REDACTED]"', value_json = '{{}}', evidence = '', rejection_reason = '',
    entities = [], concepts = [], {_NOTE_DROPPED}"""
_VERSIONS_SCRUB = f"""ALTER TABLE loom.memory_versions UPDATE
    value = '"[REDACTED]"', value_json = '{{}}', evidence = '', rejection_reason = '',
    entities = [], concepts = [], {_NOTE_DROPPED}"""
# What those clear beside the value, for a version whose value stays (`scrub_beside_value`),
# in two parts: its quotes (the evidence, a reviewer's rejection reason and a set-aside
# note, which may quote another text than the value) and the terms extracted with it. Each
# part is cleared when its flag is set, on a row that still holds some of it; with the
# digest of each part, which equal values need not share.
_MEMORY_BESIDE_SCRUB = f"""ALTER TABLE loom.memory UPDATE
    evidence = if({{quotes:Bool}}, '', evidence),
    rejection_reason = if({{quotes:Bool}}, '', rejection_reason),
    tags = if({{quotes:Bool}}, {_WITHOUT_NOTE}, tags),
    entities = if({{terms:Bool}}, [], entities), concepts = if({{terms:Bool}}, [], concepts)"""
_VERSIONS_BESIDE_SCRUB = f"""ALTER TABLE loom.memory_versions UPDATE
    evidence = if({{quotes:Bool}}, '', evidence),
    rejection_reason = if({{quotes:Bool}}, '', rejection_reason),
    tags = if({{quotes:Bool}}, {_WITHOUT_NOTE}, tags),
    entities = if({{terms:Bool}}, [], entities), concepts = if({{terms:Bool}}, [], concepts)"""
_NOTES = f"arrayFilter(t -> startsWith(t, '{SET_ASIDE_NOTE}'), tags)"
HOLDS_QUOTES = f"(evidence != '' OR rejection_reason != '' OR notEmpty({_NOTES}))"
HOLDS_TERMS = "(notEmpty(entities) OR notEmpty(concepts))"
QUOTES_DIGEST = f"lower(hex(SHA256(toJSONString((evidence, rejection_reason, {_NOTES})))))"
TERMS_DIGEST = "lower(hex(SHA256(toJSONString((entities, concepts)))))"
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
# And, under the ClickHouse authority, the tombstones `loom restore-carry apply` wrote over
# the version or a copy, each by its own version (`_carried_over`).
_CARRIED_ROWS = (
    "("
    + _REDACTED_ROWS
    + ")\n  OR (org = {org:String} AND "
    + _KEY
    + " AND has({carried:Array(UInt64)}, version) AND "
    + _UNSCRUBBED
    + ")"
)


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
    scrubs: list[Scrub], *, apply: bool, ch: _CHClient | None = None
) -> dict[str, int]:
    """Rows holding text per table, or those of them a scrub reports (`Scrub.reported`);
    with `apply`, rewrite them (a table whose count is 0 is not rewritten). A delete of
    search documents, or of memory chunks, is followed by a purge request for their
    namespace's index (`_PURGED`): the memory vector index and the memory chunk index hold
    copies of their vectors, which the index's next audit drops with a rebuild. Until then
    no search serves one, since a search takes its rows from `loom.memory_embeddings` and
    `loom.memory_chunks`."""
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
                await index_state.request_purge(
                    spec, s.params["org"], s.params["ns"], actor=_PURGE_ACTOR, ch=ch
                )
    return counts


async def delete_by_key(
    table: str,
    where: str,
    params: dict[str, Any],
    *,
    reported: str = "",
    apply: bool = True,
    ch: _CHClient | None = None,
) -> int:
    """Delete `table`'s rows matching `where`; the number deleted (none: no
    mutation is issued), or the number of them that meet `reported` when it is given
    (`Scrub.reported`). Without `apply`, the number it would delete."""
    counts = await run_scrubs(
        [Scrub(table, f"ALTER TABLE {table} DELETE", where, params, reported=reported)],
        apply=apply,
        ch=ch,
    )
    return counts[table]


def _by_key(
    org: str, memory_key: str, keys: str, besides: Sequence[str]
) -> tuple[str, dict[str, Any]]:
    """The rows whose `keys` hold `memory_key`, but those that also hold one of
    `besides`, a list bound in as many parameters as it takes (`has_one_of`)."""
    where = f"org = {{org:String}} AND has({keys}, {{key:String}})"
    params: dict[str, Any] = {"org": org, "key": memory_key}
    if besides:
        held, bound = has_one_of(keys, besides, "besides")
        where += f" AND NOT {held}"
        params |= bound
    return where, params


def _asked_in(column: str, namespace: str | None) -> tuple[str, dict[str, Any]]:
    """`Scrub.reported` and its parameter for the rows whose `column` is `namespace`; none
    when it is None, which reports every row."""
    return ("", {}) if namespace is None else (f"{column} = {{ns:String}}", {"ns": namespace})


async def delete_llm_response_cache_by_key(
    org: str,
    memory_key: str,
    *,
    namespace: str | None,
    apply: bool = True,
    besides: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> int:
    """`memory.redact`: every cached answer of the org whose window held the redacted
    key leaves with the value it quoted (without `apply`, counted). Answers the number of
    them an ask of `namespace`, the redacted memory's, stored: the others are answers to
    asks of other namespaces. None counts every one. `besides`: keys whose answers a
    delete before this one took, or would, so the answers that also hold one of them are
    not counted again."""
    where, params = _by_key(org, memory_key, "window_keys", besides)
    reported, bound = _asked_in("namespace", namespace)
    return await delete_by_key(
        "loom.llm_response_cache", where, params | bound, reported=reported, apply=apply, ch=ch
    )


async def delete_code_answers_by_key(
    org: str,
    memory_key: str,
    *,
    namespace: str | None,
    apply: bool = True,
    besides: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> int:
    """`memory.redact`: every cached code.ask answer of the org whose memory excerpts held
    the redacted key, its tombstone versions included (without `apply`, counted). Answers
    the number of them written from the memory of `namespace`, the redacted memory's
    (`memory_namespace`): the others quote a key of the same name in another namespace.
    None counts every one; `besides` as `delete_llm_response_cache_by_key`'s. The count
    that decides whether to delete reads sequentially, so it sees an answer another
    replica just stored. A lightweight delete, gone from every replica's reads when this
    returns: the table carries a vector column a mutation would rewrite."""
    where, params = _by_key(org, memory_key, "memory_keys", besides)
    reported, bound = _asked_in("memory_namespace", namespace)
    scrub = Scrub(
        "loom.code_answers",
        "DELETE FROM loom.code_answers",
        where,
        params | bound,
        reported=reported,
    )
    with sequential_reads():
        counts = await run_scrubs([scrub], apply=apply, ch=ch)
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
    org: str,
    memory_key: str,
    *,
    namespace: str | None,
    apply: bool = True,
    besides: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> int:
    """`memory.redact`: every precedent of the org that lists the redacted key, for a
    row of its window, a ranked row its window leaves out or a citation (without `apply`,
    counted). Answers the number of them an ask of `namespace`, the redacted memory's,
    stored, and takes `besides`, as `delete_llm_response_cache_by_key` does."""
    where, params = _by_key(org, memory_key, "arrayConcat(window_keys, cited_keys)", besides)
    reported, bound = _asked_in("namespace", namespace)
    return await delete_by_key(
        "loom.memory_ask_precedents", where, params | bound, reported=reported, apply=apply, ch=ch
    )


async def scrub_beside_value(
    key: IdentityKey,
    memory_id: str,
    version: int,
    *,
    quotes: bool,
    terms: bool,
    ch: _CHClient | None = None,
) -> int:
    """Clear on the named (memory_id, version) of `key` what a redaction clears beside the
    value, which stays: with `quotes` its evidence, rejection reason and set-aside note,
    which may quote another text than the value, and with `terms` the entities and
    concepts extracted with it. `loom restore-carry apply`, which refuses under the
    Postgres authority, runs it on a restored copy whose head is a version the store
    redacted while its own head serves the same value, which a redaction leaves. The key's
    live search rows copy the head's terms and tags: they are re-emitted without what is
    cleared first (`_reemit_beside`). loom.memory, whose head tells a run again whether it
    still holds what is cleared, is rewritten last. Returns the version rows rewritten; a
    second run finds none."""
    ch = ch or _default_client()
    org, namespace, agent, user_id, session_id, memory_key = key
    where = (
        "org = {org:String} AND namespace = {ns:String} AND agent = {agent:String} "
        "AND user_id = {u:String} AND session_id = {sid:String} AND memory_key = {key:String} "
        "AND memory_id = {mid:UUID} AND version = {v:UInt64} "
        f"AND (({{quotes:Bool}} AND {HOLDS_QUOTES}) OR ({{terms:Bool}} AND {HOLDS_TERMS}))"
    )
    params = {
        "org": org,
        "ns": namespace,
        "agent": agent,
        "u": user_id,
        "sid": session_id,
        "key": memory_key,
        "mid": memory_id,
        "v": version,
        "quotes": quotes,
        "terms": terms,
    }
    scrubs = [
        Scrub("loom.memory_versions", _VERSIONS_BESIDE_SCRUB, where, params),
        Scrub("loom.memory", _MEMORY_BESIDE_SCRUB, where, params),
    ]
    if not any((await run_scrubs(scrubs, apply=False, ch=ch)).values()):
        return 0
    await _reemit_beside(key, quotes=quotes, terms=terms, ch=ch)
    return sum((await run_scrubs(scrubs, apply=True, ch=ch)).values())


# The columns `memory_versions_mv` copies from loom.memory, by name: the persisted ones
# and the retention days a write stamps (tests/unit/test_restore_carry_cli.py ties them).
HISTORY_COLUMNS = (*MEMORY_PERSISTED_COLS, "retention_days", "org_retention_days", "warm_days")
_VERSION_OF_KEY = (
    "org = {org:String} AND namespace = {ns:String} AND agent = {agent:String} "
    "AND user_id = {u:String} AND session_id = {sid:String} AND memory_key = {key:String} "
    "AND memory_id = {mid:UUID} AND version = {v:UInt64}"
)
_HISTORY_HELD = f"SELECT count() AS n FROM loom.memory_versions WHERE {_VERSION_OF_KEY}"
_HISTORY_FROM_HEAD = (
    f"INSERT INTO loom.memory_versions ({', '.join(HISTORY_COLUMNS)}) "
    f"SELECT {', '.join(HISTORY_COLUMNS)} FROM loom.memory FINAL "
    f"WHERE {_VERSION_OF_KEY} AND tombstoned_at IS NULL"
)


def _version_params(key: IdentityKey, memory_id: str, version: int) -> dict[str, Any]:
    """The parameters of `_VERSION_OF_KEY` for `key`'s version `(memory_id, version)`."""
    org, namespace, agent, user_id, session_id, memory_key = key
    return {
        "org": org,
        "ns": namespace,
        "agent": agent,
        "u": user_id,
        "sid": session_id,
        "key": memory_key,
        "mid": memory_id,
        "v": version,
    }


async def keep_history_row(
    key: IdentityKey, memory_id: str, version: int, *, ch: _CHClient | None = None
) -> None:
    """Write the history row of `key`'s head `(memory_id, version)` from its loom.memory
    row, as `memory_versions_mv` copies it, when loom.memory_versions holds none: a backup
    copies its tables one after another, so a restored copy can hold a head whose history
    row it lacks. `loom restore-carry apply` writes it for a head it kept with what it
    cleared beside the value (`scrub_beside_value`), and for a head it scrubbed in place or
    found marked, which a later export reads from that row, once a later write replaced
    the head too (`restore_carry._KEPT_HEADS`, `restore_carry._REDACTIONS`), and for a head
    before its delete's tombstone, which a redaction of the version reaches through it."""
    ch = ch or _default_client()
    params = _version_params(key, memory_id, version)
    held = await ch.query_one(_HISTORY_HELD, params)
    if held is None or not int(held["n"]):
        await ch.execute(_HISTORY_FROM_HEAD, params)


_KEY_ROWS = (
    "org = {org:String} AND namespace = {ns:String} AND agent = {agent:String} "
    "AND user_id = {u:String} AND session_id = {sid:String} AND memory_key = {key:String}"
)
# The traces of the key's history tombstones an apply wrote, the versions it holds, and
# when the life of the memory id began: every version of one life keeps the `created_at`
# of its first write, from which a namespace's retention counts, and a write after a
# delete starts another, with an id of its own.
_KEY_HISTORY = (
    "SELECT groupArrayIf(source_trace, tombstoned_at IS NOT NULL "
    "AND startsWith(source_trace, {carried:String})) AS traces, "
    "groupArray(version) AS versions, minIf(created_at, memory_id = {mid:UUID}) AS first "
    f"FROM loom.memory_versions WHERE {_KEY_ROWS}"
)


async def _kept_key_history(ch: _CHClient, params: dict[str, Any]) -> dict[str, Any]:
    """`_KEY_HISTORY` of `params`' key and memory id: one row, an aggregate's."""
    row = await ch.query_one(_KEY_HISTORY, params | {"carried": RESTORE_CARRY_TRACE})
    assert row is not None
    return row


def _kept_row(params: dict[str, Any], at: datetime, first: Any, **cols: Any) -> dict[str, Any]:
    """A history row `loom restore-carry` keeps of `params`' version: its identity, key,
    memory id and version, created when its memory id's first row the copy holds was, else
    at `at`, the removal's time, from which a namespace's retention counts as from the
    other rows of its life, and `cols`. Inserted, it takes its namespace's retention
    stamps."""
    created = first if isinstance(first, datetime) and first.year > 1970 else at
    return {
        "org": params["org"],
        "namespace": params["ns"],
        "agent": params["agent"],
        "user_id": params["u"],
        "session_id": params["sid"],
        "memory_key": params["key"],
        "memory_id": params["mid"],
        "version": int(params["v"]),
        "created_at": created,
        "updated_at": at,
        **cols,
    }


async def keep_history_tombstone(
    key: IdentityKey,
    memory_id: str,
    version: int,
    *,
    memory_type: str,
    actor: str,
    source_class: str,
    expire_reason: str,
    at: datetime,
    trace: str,
    below: int | None = None,
    removed: int | None = None,
    label: Mapping[str, Any] | None = None,
    apply: bool = True,
    ch: _CHClient | None = None,
) -> bool:
    """Write a tombstone of `key` with `trace`, and a sweep's marker as `expire_reason`
    for a sweep's, of `memory_id` at `at` (naive UTC), into loom.memory_versions alone,
    holding no value, unless it holds the tombstone an apply of any record wrote for the
    same delete, whose trace names it alike after the record's export time: `loom
    restore-carry apply` writes it for the delete of `version` of a key whose deleted
    value a restored copy holds no live row of, before it retires what the copy holds
    derived from it, so a later export of the copy reads the delete from it
    (`restore_carry._DELETES`), whose trace names its version. It is written at `version`,
    or the one above when the history holds a row there, the store's tombstone that names
    no removal, which it would replace; with a live head of the key, the write after the
    delete, only below it (`below`), and else at the highest version below it free above
    `removed`, the newest version the delete removed, whose trace names its own: a
    memory.delete_version's head can lie between the version it checked and its
    tombstone. A head in loom.memory would serve nothing either, and its key's next write
    lands above it. `actor` and `source_class` are those of the row the delete removed, and
    `label` what its label columns hold: the tombstone keeps them, as the store's does
    (`build_memory_version_row`). Returns whether the history holds it, or with `apply`
    false would: False when no such version is free, and nothing is written."""
    ch = ch or _default_client()
    params = _version_params(key, memory_id, version)
    history = await _kept_key_history(ch, params)
    named = trace.rpartition("@")[2]
    if any(str(t).rpartition("@")[2] == named for t in history["traces"]):
        return True
    taken = {int(v) for v in history["versions"]}
    if (v := _free_version(version, taken, below=below, removed=removed)) is None:
        if below is None:
            raise RuntimeError(
                "the copy's history holds rows of the key at the delete's version and above"
            )
        return False
    if apply:
        row = _kept_row(
            params | {"v": v},
            at,
            history["first"],
            memory_type=memory_type,
            value="",
            status="tombstoned",
            tombstoned_at=at,
            expire_reason=expire_reason,
            source_trace=trace,
            actor=actor,
            source_class=source_class,
            **(label or {}),
        )
        await ch.insert("loom.memory_versions", [row])
    return True


def _free_version(
    version: int, taken: set[int], *, below: int | None, removed: int | None
) -> int | None:
    """The version `keep_history_tombstone` writes at: `version` or the one above, below
    `below`, else the highest below `below` above `removed`, the first `taken` holds no
    row at; None for none."""
    tried: Iterable[int] = (version, version + 1)
    if below is not None and removed is not None:
        tried = itertools.chain(tried, range(below - 1, removed, -1))
    for v in tried:
        if (below is None or v < below) and (removed is None or v > removed) and v not in taken:
            return v
    return None


async def keep_history_redaction(
    key: IdentityKey,
    memory_id: str,
    version: int,
    *,
    content_sha256: str,
    at: datetime,
    reason: str,
    trace: str,
    actor: str,
    source_class: str,
    label: Mapping[str, Any] | None = None,
    ch: _CHClient | None = None,
) -> None:
    """Write the history row of `key`'s version `(memory_id, version)` as a redaction at
    `at` (naive UTC) for `reason` leaves it, keeping `content_sha256` and holding the
    marker for a value, with `trace`, into loom.memory_versions alone, when it holds no
    row of that version: `loom restore-carry apply` writes it for a redaction of a version
    a restored copy lacks, before it scrubs what the copy holds of the version's text, so
    a later export of the copy reads the redaction from it (`restore_carry._REDACTIONS`).
    `actor` and `source_class` are those of the store's row of the version, which its
    redaction left, and `label` what that row's label columns hold: this row keeps them, so
    it names its writer and its class and is served to that row's readers as that row is."""
    ch = ch or _default_client()
    params = _version_params(key, memory_id, version)
    held = await ch.query_one(_HISTORY_HELD, params)
    if held is not None and int(held["n"]):
        return
    history = await _kept_key_history(ch, params)
    row = _kept_row(
        params,
        at,
        history["first"],
        value=REDACTED_VALUE,
        content_sha256=content_sha256,
        redacted_at=at,
        redaction_reason=reason,
        source_trace=trace,
        actor=actor,
        source_class=source_class,
        **(label or {}),
    )
    await ch.insert("loom.memory_versions", [row])


class SearchRowUnwritten(RuntimeError):
    """A search row of the head's text that a carried redaction re-emits and the write did
    not take, as one whose head moved since it was read: the row keeps what the redaction
    removed, and a run again reaches it. Its type names it on the apply's line, which
    prints no error's text."""


class SearchRowUnproven(RuntimeError):
    """A search row stored without a content hash that holds what a carried redaction
    removes from the head's rows, and whose excerpt does not prove it of the head's text
    (`_hashed_as_head`): the write refuses a row without its head's hash, and another
    text's row must not take that hash, so the row keeps what the redaction removed and a
    run again fails on it until `memory.reindex` with `force` rebuilds the key's rows from
    its head. Its type names it on the apply's line, which prints no error's text."""


def _hashed_as_head(
    rows: list[dict[str, Any]], head: Any
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The key's live search `rows`, each private one stored without a real content hash (by
    a build before hashes, or copied from such a row) that holds the text of `head` given
    the head's hash, and apart, those of them it does not prove so. The write refuses a
    search row whose hash does not hash its head's value (`refusals._embedding_sources`),
    which such a row's placeholder never does. A row is the head's when its excerpt is the
    one the head's value builds (`embedding_texts`) and holds that text whole: the row's
    vector embeds that excerpt too. A clipped excerpt is the start of every text that starts
    so, and another build's excerpt of the same text differs, which proves no other text
    either. A head without a real hash proves no row."""
    if head is None or not is_content_hash(hash_text(head.content_sha256)):
        return rows, []
    excerpt: str | None = None
    out: list[dict[str, Any]] = []
    unproven: list[dict[str, Any]] = []
    for r in rows:
        if r.get("scope") == "private" and not is_content_hash(hash_text(r.get("content_sha256"))):
            if excerpt is None:
                value_text = stored_value_text(head)
                excerpt = embedding_texts(
                    str(head.memory_type), head.value, value_text, str(head.memory_key)
                )[0]
            if len(excerpt) < EXCERPT_LIMIT and str(r.get("content_excerpt") or "") == excerpt:
                r = r | {"content_sha256": hash_text(head.content_sha256)}
            else:
                unproven.append(r)
        out.append(r)
    return out, unproven


async def reemit_head_terms(
    key: IdentityKey, head: Any, *, apply: bool, ch: _CHClient | None = None
) -> bool:
    """For `loom restore-carry` in a restored copy: the key's live private search rows of
    the text of `head`, its live head, that name an entity or concept the head does not, or
    carry a set-aside note it does not, a later version's of the same text, which a backup
    that copied the search rows after the memory tables holds with what that version named,
    and a redaction of it removed. Each is re-emitted with the head's entities, concepts
    and status and without those notes, as `heal_divergent_entities` re-emits a row whose
    entities left its head's and `_reemit_beside` one whose note was cleared: the head
    stays searchable. The write refuses a search row whose status is not its head's
    (`refusals._embedding_sources`), and that version's may be another. A row stored
    without a content hash is of the head's text by its excerpt, and takes the head's hash
    (`_hashed_as_head`). A tag but a note is the caller's label, which a redaction leaves.
    Returns whether any is held; without `apply`, counted and left. Raises
    `SearchRowUnproven`, with or without `apply`, when a row without a hash that names
    such a term or note is not proved of the head's text, before any row is written, and
    `SearchRowUnwritten` when a row is not written."""
    from server.memory.store.embeddings import live_embedding_rows_for_key, reemit_rows

    if head is None or not is_content_hash(str(head.content_sha256 or "")):
        return False
    org, namespace, agent, user_id, session_id, memory_key = key
    ch = ch or _default_client()
    rows, unproven = _hashed_as_head(
        await live_embedding_rows_for_key(
            ch,
            org=org,
            namespace=namespace,
            agent=agent,
            user_id=user_id,
            session_id=session_id,
            memory_key=memory_key,
        ),
        head,
    )
    # A search row stores its entities lowercased.
    entities = {str(e).lower() for e in head.entities or ()}
    concepts = {str(c) for c in head.concepts or ()}
    notes = {str(t) for t in head.tags or () if str(t).startswith(SET_ASIDE_NOTE)}

    def foreign_notes(r: dict[str, Any]) -> list[str]:
        return [t for t in r.get("tags") or () if t.startswith(SET_ASIDE_NOTE) and t not in notes]

    def names_more(r: dict[str, Any]) -> bool:
        return bool(
            not {str(e).lower() for e in r.get("entities") or ()} <= entities
            or not {str(c) for c in r.get("concepts") or ()} <= concepts
            or foreign_notes(r)
        )

    if any(names_more(r) for r in unproven):
        raise SearchRowUnproven("a search row without a hash is not proved of the head's text")
    stale = [
        r
        for r in rows
        if r.get("scope") == "private"
        and str(r.get("content_sha256") or "") == head.content_sha256
        and names_more(r)
    ]
    if apply:
        terms = {
            "entities": list(head.entities or ()),
            "concepts": list(head.concepts or ()),
            "status": head.status,
        }
        for r in stale:
            tags = [t for t in r.get("tags") or () if t not in foreign_notes(r)]
            if not await reemit_rows([r], terms | {"tags": tags}, ch=ch):
                raise SearchRowUnwritten("a search row of the head's text was not rewritten")
    return bool(stale)


async def _reemit_beside(key: IdentityKey, *, quotes: bool, terms: bool, ch: _CHClient) -> None:
    """The key's live search rows, which copy the head's terms and tags, re-emitted without
    what `scrub_beside_value` clears on the head, and with the head's status, since the
    write refuses a search row whose status is not its head's: with `terms` the terms,
    every row, and with `quotes` the set-aside note, each row that holds one. A row stored
    without a content hash is of the head's text by its excerpt, and takes the head's hash
    (`_hashed_as_head`). Raises before the version rows are rewritten, so that a run again
    finds them holding what is cleared and reaches the row: `SearchRowUnproven`, before any
    row is written, when a row without a hash that holds what is cleared is not proved of
    the head's text, and `SearchRowUnwritten` when a row of the head's text is not
    written."""
    from server.memory.store.embeddings import live_embedding_rows_for_key, reemit_rows
    from server.memory.store.reads import memory_rows_by_identity_keys

    org, namespace, agent, user_id, session_id, memory_key = key
    head = (await memory_rows_by_identity_keys([key], ch=ch, sequential=True)).get(key)
    rows, unproven = _hashed_as_head(
        await live_embedding_rows_for_key(
            ch,
            org=org,
            namespace=namespace,
            agent=agent,
            user_id=user_id,
            session_id=session_id,
            memory_key=memory_key,
        ),
        head,
    )
    if any(
        (terms and (r.get("entities") or r.get("concepts")))
        or (quotes and any(t.startswith(SET_ASIDE_NOTE) for t in r.get("tags") or ()))
        for r in unproven
    ):
        raise SearchRowUnproven("a search row without a hash is not proved of the head's text")
    by_tags: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for r in rows:
        by_tags.setdefault(tuple(r.get("tags") or ()), []).append(r)
    for tags, group in by_tags.items():
        overrides: dict[str, Any] = {"entities": [], "concepts": []} if terms else {}
        kept = [t for t in tags if not t.startswith(SET_ASIDE_NOTE)]
        if quotes and len(kept) < len(tags):
            overrides["tags"] = kept
        if not overrides:
            continue
        if head is not None:
            overrides["status"] = head.status
        own = sum(
            head is not None and str(r.get("content_sha256") or "") == head.content_sha256
            for r in group
        )
        if await reemit_rows(group, overrides, ch=ch) < own:
            raise SearchRowUnwritten("a search row of the head's text was not rewritten")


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
    call, under either authority. Under the ClickHouse authority, a tombstone `loom
    restore-carry apply` wrote over the named version or a copy scrubbed with it, which its
    trace names, holds that text past any version of other text, and is scrubbed with the
    copies (`_carried_over`); the Postgres authority's copies are its journal's alone.
    Returns the later copies scrubbed."""
    ch = ch or _default_client()
    org, namespace, agent, user_id, session_id, memory_key = key
    if pg.enabled():
        # ClickHouse's versions of the key, which hold those past the journal's horizon.
        held = await _key_history(key, memory_id, version, settings="", ch=ch)
        delivered = [v for v, _, _ in held]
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
        carried: list[int] = []
        mark = _MARK_FIRST_REDACTED
    else:
        live = head[1] if head and UUID(str(head[0])) == UUID(str(memory_id)) else None
        held = await _key_history(key, memory_id, version, settings=_SEQUENTIAL, ch=ch)
        copies = later_copies([v for v, _, _ in held], version, live=live)
        # By their own versions: one past a version of other text leaves that version.
        carried = sorted(_carried_over(held, {version, *copies}, live=live) - set(copies))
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
        # The copies that follow it, each its text: no version of other text lies between.
        "last": max(copies, default=version),
        "ts": when,
        "rb": reason_blob,
        "anonymized": ANONYMIZED_REASON,
    }
    rows = _REDACTED_ROWS
    if carried:
        rows, params["carried"] = _CARRIED_ROWS, carried
    for update in (_MEMORY_SCRUB, _VERSIONS_SCRUB):
        await mutate_org(
            [org],
            f"{update}{mark}\nWHERE {rows}\nSETTINGS mutations_sync = 2",
            params=params,
            client=ch,
        )
    return sorted({*copies, *carried})


async def _key_history(
    key: IdentityKey,
    memory_id: str,
    version: int,
    *,
    settings: str,
    ch: _CHClient,
) -> list[tuple[Version, str, bool]]:
    """The key's versions of the memory in ClickHouse from `version` on, ascending, each
    with its `source_trace` and whether it is a tombstone: what
    `redaction_lineage.later_copies` follows, and the tombstones `_carried_over` takes. No
    lock holds the key here: a restore of the redacted text landing during the redaction
    is a copy and is scrubbed too, so the text does not come back."""
    org, namespace, agent, user_id, session_id, memory_key = key
    rows = await ch.query_all(
        f"""
        SELECT version, toStringCutToZero(content_sha256) AS sha, source_trace,
               tombstoned_at IS NOT NULL AS tombstoned
        FROM loom.memory_versions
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
    return [
        (Version(int(r["version"]), str(r["sha"])), str(r["source_trace"]), bool(r["tombstoned"]))
        for r in rows
    ]


def _carried_over(
    held: Sequence[tuple[Version, str, bool]], reached: set[int], *, live: int | None
) -> set[int]:
    """The versions in `held` below the live head (`live`, None for none) that are
    tombstones `loom restore-carry apply` wrote over one of the `reached` versions, which
    each one's trace names (`restore_carry_copied`): it holds that version's text past any
    version of other text between them, which a backup that copied the history after the
    head can hold, and under a placeholder hash, which names no text to follow. A row that
    is no tombstone is left out: a build before the marker was reserved lets a caller write
    it."""
    return {
        v.version
        for v, trace, tombstoned in held
        if tombstoned
        and (live is None or v.version < live)
        and restore_carry_copied(trace) in reached
    }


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


async def profile_versions_built_from(
    org: str, namespace: str, user_id: str, memory_id: str, *, ch: _CHClient | None = None
) -> list[tuple[str, int]]:
    """The (memory id, version) of each of the user's profile versions built from
    `memory_id`, redacted or not, in ClickHouse: the ones a redaction of the memory
    scrubs the derived rows of (`redact_versions`)."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT toString(memory_id) AS mid, version FROM loom.memory_versions
        WHERE org = {{org:String}} AND {_BUILT_FROM}
        """,
        params={"org": org, "ns": namespace, "u": user_id, "mid": memory_id},
    )
    return [(str(r["mid"]), int(r["version"])) for r in rows]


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
    any_writer: bool = False,
    ch: _CHClient | None = None,
) -> int:
    """One past the highest index of the key's `memory.set` chunk rows, retired ones
    included (0 with none): how far a plan of a live head must reach to name every chunk
    it wrote. With `any_writer`, of the rows a removal reads (`set_chunks._key_chunks`):
    any agent's, of `user_id` or stamped '-', since one value's rows of the key collapse
    into one whoever wrote it last."""
    ch = ch or _default_client()
    writer = (
        "user_id IN ('-', {u:String})"
        if any_writer
        else "agent = {a:String} AND user_id = {u:String}"
    )
    row = await ch.query_one(
        f"""
        SELECT ifNull(maxOrNull(chunk_index) + 1, 0) AS n FROM loom.memory_chunks
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {writer}
          AND session_id = {{s:String}} AND parent_memory_key = {{k:String}}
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


async def purge_derived_facts(
    key: IdentityKey, sha: str, *, apply: bool = True, ch: _CHClient | None = None
) -> int:
    """Delete the derived facts stated beside the text of content hash `sha` on `key` and
    those of the key stored with no hash (`derived_fact_scrub`); returns how many the
    count found. The count, which decides whether the delete runs, reads sequentially, as
    `delete_code_answers_by_key` does. It finds the facts the table holds on the replica
    it reads: `write_derived_facts` does not wait for its rows to reach the table, and a
    repeat of the redaction deletes a fact stored later. Without `apply`, counted and
    left."""
    with sequential_reads():
        counts = await run_scrubs([derived_fact_scrub(key, sha)], apply=apply, ch=ch)
    return counts["loom.derived_facts"]


# Above every version: the bound of a search row that no version keeps.
_NEVER = 2**64 - 1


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
    them: the expiry's marker stamped it, not a redaction. Nor is a folded profile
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


class SharedCopy(NamedTuple):
    """A loom.shared version promoted from the redacted key: its key and version, the
    key's next shared version from any source (0 when it is the newest), and its stored
    value."""

    memory_key: str
    version: int
    next_shared_version: int
    value: str
    # The newest version loom.shared itself holds of the key, 0 for none: read in a restored
    # copy, whose backup may have taken that table before the copy's promotion. None in the
    # store, which holds the copy's version there or a later one.
    newest: int | None = None

    @property
    def held(self) -> bool:
        """Whether the key serves this version or a later one."""
        return self.newest is None or self.newest >= self.version

    @property
    def rows_from(self) -> int:
        """The version its search rows go from: 0 for every one below it too, which it
        replaced, unless the key serves an earlier version still."""
        return self.version if self.newest and not self.held else 0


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


def earliest_next_shared(*versions: int) -> int:
    """The earliest of a shared copy's known next versions, 0 standing for none known: a
    scrub of the copy reaches up to it, and with none past every later version."""
    return min((v for v in versions if v), default=0)


def next_shared_after(versions: Sequence[int], version: int) -> int:
    """The first of a key's ascending shared `versions` above `version`, 0 for none."""
    return next((v for v in versions if v > version), 0)


async def shared_key_versions(
    org: str, keys: Iterable[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], list[int]]:
    """The shared versions from any source of each (namespace, key) of `keys`, ascending,
    from loom.shared and its history, as `shared_copies` reads them, a slice of keys at a
    time."""
    rows = await query_all_sliced(
        ch or _default_client(),
        "SELECT namespace, memory_key, groupUniqArray(version) AS versions FROM ("
        "SELECT namespace, memory_key, version FROM loom.shared WHERE org = {org:String} "
        "AND (namespace, memory_key) IN {keys:Array(Tuple(String, String))} UNION ALL "
        "SELECT namespace, memory_key, version FROM loom.shared_versions "
        "WHERE org = {org:String} "
        "AND (namespace, memory_key) IN {keys:Array(Tuple(String, String))}) "
        "GROUP BY namespace, memory_key " + _SEQUENTIAL,
        {"org": org, "keys": sorted(set(keys))},
        "keys",
    )
    return {
        (str(r["namespace"]), str(r["memory_key"])): sorted(map(int, r["versions"])) for r in rows
    }


async def newest_shared_versions(
    org: str, namespace: str, keys: Iterable[str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """The newest version loom.shared holds of each key of `keys`, which is the one the key
    serves; a key it holds no row of is left out. Its history is not asked: a backup that
    took loom.shared first may hold a later version there, which the restored copy does
    not serve."""
    rows = await query_all_sliced(
        ch or _default_client(),
        "SELECT memory_key, max(version) AS newest FROM loom.shared "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND memory_key IN {keys:Array(String)} GROUP BY memory_key " + _SEQUENTIAL,
        {"org": org, "ns": namespace, "keys": sorted(set(keys))},
        "keys",
    )
    return {str(r["memory_key"]): int(r["newest"]) for r in rows}


async def scrub_shared_copies(
    org: str,
    namespace: str,
    source: str,
    copies: Sequence[SharedCopy],
    *,
    apply: bool = True,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """Purge the shared search rows under the `copies`' keys, then scrub the copies'
    values; the rows that held text, per table (without `apply`, counted and left). A
    key's rows go below the next shared version after its last copy, or all of them when
    that copy is the newest: a promotion writes its vector at the copy's version, a demote
    and the embedding worker above it, and the rows below are older shared versions it
    replaced, which `FINAL` would serve once the copy's rows are gone. A row from the
    copy's version on that serves the scrubbed value and nothing else stays: a scrub
    leaves none, so it is that of a promotion of that value as a key's own text. Its
    excerpt opens with that value, or, when its source's key is so long that the clip cut
    the value short, with the part of it left before the key (`cut_openings`). In a
    restored copy that serves an earlier version of the key (`newest`), the rows below the
    copy stay, and every one from it on goes, which would hide them. The counts that
    decide whether a statement runs read sequentially, so they see a vector another
    replica just wrote, such as the embedding worker's for a copy's stub."""
    # Each key's last copy decides its bound; one the key does not serve yet has its own.
    last = {(c.memory_key, c.rows_from): c for c in sorted(copies, key=lambda c: c.version)}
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
            "AND arrayExists(b -> b.1 = memory_key AND version >= b.2 "
            "AND (b.4 = 0 OR version < b.4) AND NOT (version >= b.3 "
            "AND content_sha256 = {scrubbed_sha:String} "
            "AND (startsWith(content_excerpt, {redacted:String}) "
            "OR (lengthUTF8(content_excerpt) >= {limit:UInt32} "
            "AND arrayExists(o -> startsWith(content_excerpt, o), {cut:Array(String)})))), "
            "{bounds:Array(Tuple(String, UInt64, UInt64, UInt64))})",
            {
                **ns_params,
                "a": SHARED_AGENT,
                "keys": sorted({c.memory_key for c in copies}),
                "bounds": sorted(
                    (k, start, c.version if c.held else _NEVER, c.next_shared_version)
                    for (k, start), c in last.items()
                ),
                "scrubbed_sha": REDACTED_SHA256,
                "redacted": REDACTED_VALUE,
                "limit": EXCERPT_LIMIT,
                "cut": cut_openings(REDACTED_VALUE),
            },
        ),
        Scrub("loom.shared", _SHARED_SCRUB, copies_where, copies_params),
        Scrub("loom.shared_versions", _SHARED_VERSIONS_SCRUB, copies_where, copies_params),
    ]
    with sequential_reads():
        return await run_scrubs(scrubs, apply=apply, ch=ch)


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
    "OPERAND_PAGE",
    "REDACTED_VALUE",
    "RedactedOperands",
    "Scrub",
    "SharedCopy",
    "derived_fact_scrub",
    "earliest_next_shared",
    "key_derivative_scrubs",
    "key_versions",
    "kind_record_scrubs",
    "kind_records",
    "newest_shared_versions",
    "next_shared_after",
    "next_operand_namespace",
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
    "shared_copies",
    "shared_key_versions",
]
