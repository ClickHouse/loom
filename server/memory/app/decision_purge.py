"""The purge of mined decisions (docs/architecture/decision-lineage.md, "Purge"): every
version and copy of the extractor's decisions, under every `memory_id` a key ever held,
when the document they were mined from is removed for privacy or a speaker is erased.

Per namespace, in groups of at most `GROUP_KEYS` keys: the ids and records are read first, and the
names only the group's rows hold are pruned from the entity alias map (again once its rows are
gone); then, inside the rule-256 fence a forget takes (`refusals.forget_fence`), the heads are read
again and each one's label (under the key's other name where the namespace holds none) is joined
into the label its key's edges record (not for a decision move, whose `deleted` edges no count
takes, nor for an erasure that takes both names, whose confirm deletes them, but for a group holding
a key whose row under the other name the caller keeps, whose edges it writes `deleted`), then come
the Postgres authority's rows (the memory heads, then the record heads and the record jobs' copies,
each step waiting out the sends it scrubbed), under Postgres the wait for the namespace's content
sends in flight, for a decision move or the removal of a move's copy the check that the store the
decision moves to or stays in holds every change request of theirs written since the move's stamp
(`AsksLeft`), and then every other ClickHouse table of `DECISION_PURGE_TABLES`; then a residue
check, of the Postgres heads too; then, for the keys with nothing left here that a residue check
under the key's other name (the derived shadow, where a labelled write stored a decision) finds rows
of, the same steps there but the label's record, and a residue check again (`_purge_other_name`);
and only for the keys with nothing left under either name, but a row under the other name a person
or a process stands behind that the caller keeps (`purge_keys`' `kept_there`), once each one's
lineage links are deleted under the review lease of the row it held
(`decision_lineage_links.erase_purged`, which also sends the set of each decision that links to it
without that link, or with the link naming the namespace that holds it once its rows here are gone),
are the lineage edges written `deleted`, each keeping the label it recorded and, for a key whose row
under the other name stays, why it stays (`kept_by`). A key whose rows are still readable (a running
mutation, a fence that was busy, a delivery that landed during the deletes) or whose links were not
deleted keeps its edges and is answered unconfirmed, for the caller's next call, as is the group
while a content send of its namespace may still land. No content refusal is recorded: a purged
decision is not refused. Under Postgres the keys' content keys go with their rows and mark the org
owed a retirement: they are unreadable after its next one, which no edge waits for.

`purge_derived` runs the same group steps over the rows any writer derived from a decision
a provider's terms purge (`removals.TERMS_CAUSES`), one call for the rows under each name,
each group one identity's keys, with records of any schema and the tables only a derived
row fills (`DERIVED_PURGE_TABLES`); a row its caller keeps at one of the keys keeps what
serves it there. `purge_key_derived` runs once per derived purge
(`decision_cascade_acts.purge_derived_of`), before its per-name calls, for the rows of both
names: what a write or an ask records under the namespace's name, the cached answers citing
the keys and, for the keys it takes whole, the statements that name no writer. The
mutations of every group's rows go once, after the groups, so one writer's never keeps the
next waiting. Its residue check alone confirms a row, and no lineage edge is written: a
derived extractor decision's are its own cascade's. A group that fails is the next pass's,
and a stopped pass starts no further group.

`purge_keys` runs `purge_decisions`' steps over the keys of another identity, with no
lineage and under the namespace's name alone: the shared proven-query records a user erasure
removes by their writer. `purge_other_name` runs them under the keys' other name alone,
with no lineage: what a privacy removal's version plan takes there beside a decision that
stays, once the org's cached answers and precedents citing a key with rows there are
deleted (`_drop_cited`). Where that name holds a row the plan does not purge whole,
`redact_other_name` redacts there only the memory versions that state a text such a plan
purges, strips or scrubs (`stating_under_other_name`). `stating_under_own_name` and
`redact_own_name` find and redact, under the key's own name, the memory versions that state
a text an extractor actor wrote under either name, for the lineage worker's residue pass
where it keeps a row living on under the namespace's name. `erase_edges` deletes the
`deleted` edges of keys of an erasure's keep whose rows are gone from both names, each at
the version it read, as the confirm of an erasure that took both names deletes them.

`settle_versions` and `purge_versions` apply a removal's plan for one decision that keeps
some of its versions (`decision_removal.decide_versions`): the first settles the versions
that stay, without what the removed sources gave them, and moves the row off those that
go, and the second purges those, which waits while the mutation tables are behind.
`clear_tags` takes the people tags such a plan leaves stale off the decision's row, and
`clear_people` a person's people tags off every row of a decision a speaker erasure keeps,
under the namespace's name and its derived shadow's.
"""

from __future__ import annotations

import functools
import logging
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, Literal, NamedTuple

from server.core import (
    ch_params,
    content_deliveries,
    governance_journal,
    lease_writes,
    namespace_write_marks,
    pg,
    rmt_carry,
)
from server.core.ch import decision_reads, sequential_reads, write_limit_s
from server.core.datetimes import UNIX_EPOCH, as_aware_utc
from server.core.errors import PreconditionFailedError
from server.core.hashing import sha256_value
from server.core.naming import key_names, target_of
from server.erasure.app import entity_names
from server.memory.app import (
    curation,
    decision_current,
    decision_lineage_links,
    graph_write_marks,
    webhooks,
)
from server.memory.app.decisions import parse_record_json
from server.memory.app.records import RecordChange, restamp_records
from server.memory.domain.decision_lineage_links import NONE_MOVED
from server.memory.domain.decision_people import (
    People,
    field_keys,
    key_tags,
    keyless,
    read_people,
    without_fields,
)
from server.memory.domain.decision_rederive import states_nothing, stripped
from server.memory.domain.decision_removal import VersionPlan
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_statement import stage_forms
from server.memory.domain.labels import left_by_a_move
from server.memory.domain.lineage import (
    CASCADE_ACTOR,
    ERASURE_CAUSE,
    EXTRACTOR_AGENT,
    MOVED_CAUSE,
    RESTORED,
    MemoryKey,
    purged_label,
)
from server.memory.domain.proposal_review import other_name
from server.memory.domain.provenance import pipeline_actor
from server.memory.domain.redaction_lineage import SOURCE_REMOVAL_SCRUB_REASON, statement_hashes
from server.memory.domain.set_chunk_session import set_chunk_session_id
from server.memory.domain.trust import row_content_sha256
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX
from server.memory.domain.webhook_events import memory_change
from server.memory.store import (
    change_requests,
    decision_reviews,
    decision_sources,
    find_history_target,
    insert_versions_over_heads,
    memory_rows_by_identity_keys,
    pg_memory,
    pg_records,
    pg_shared,
    purge_kind_records,
    records,
    redaction,
    refusals,
)
from server.memory.store import decision_purge as store
from server.memory.store.lifecycle import downgrade_consolidated_dependents
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.rows import (
    IDENTITY_COLUMNS,
    IdentityKey,
    KeyInNamespace,
    MemoryRow,
    build_memory_version_row,
    next_version,
    version_over,
)
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

# not a setting: one mutation running and one queued, per table (ClickHouse orders a
# table's mutations across all parts; a sum over tables would let one table queue six)
MUTATIONS_AHEAD_PER_TABLE: Final = 2
# not a setting: the share of the fence block's time left the wait for content sends may
# take; the rest is the ClickHouse deletes'
SENDS_SHARE: Final = 0.5
# The fence block's mark of ClickHouse sends whose outcome is unknown if the block fails.
Uncertain = Callable[[bool], None]
# The tables a purge deletes from by mutation, as a statement names them.
MUTATION_TABLES: Final = tuple(f"loom.{t}" for t in store.MUTATION_TABLES)
# No key whose row under the other name a purge keeps (`purge_keys`' `kept_there`).
NONE_KEPT: Final[Mapping[str, str]] = MappingProxyType({})


class HeadsMoved(Exception):
    """A group of a purge whose caller read its keys' heads under their review leases
    (`purge_keys`'s `held_at`) deleted nothing: the heads of `keys` stand at another
    version than the caller read, so a write it did not see would go with them."""

    def __init__(self, keys: Sequence[str]) -> None:
        super().__init__(f"decisions written since their read: {', '.join(keys)}")
        self.keys = tuple(keys)


# No key with a stamp: every change request of a purged key counts (`purge_keys`).
NO_STAMPS: Final[Mapping[str, int]] = MappingProxyType({})


class AsksLeft(Exception):
    """A group of a purge that names a store to hold its keys' change requests
    (`purge_keys`'s `asks_in`) ran none of its ClickHouse deletes: that store, the one a
    decision move carries its decisions to or the one the decision whose copy the purge
    removes stays in, lacks a request of theirs, such as an ask filed after the move's copy
    or on the copy, which the delete by memory id would take. Under Postgres the authority's
    deletes ran before the check, which follows the wait for the namespace's content sends.
    `ids`: each such key with every memory id whose requests count for it (those it holds,
    or those `purge_keys`'s `asks_of` names), for the caller to copy the requests of before
    it calls again: a carry raises the key's stamp for this store's checks to the one it
    drew before its copy (`decision_moves._raise_stamps`), which then stands for every
    request of those ids at or below it."""

    def __init__(self, ids: Mapping[str, Collection[str]]) -> None:
        super().__init__(f"change requests not carried: {', '.join(sorted(ids))}")
        self.ids = {k: frozenset(held) for k, held in ids.items()}


class Redaction(NamedTuple):
    """What a redaction under a key's other name left (`redact_other_name`): whether a
    version it was to redact is still unredacted there or not yet in ClickHouse's history,
    and how many it refused as the row's live head, which no later call redacts either."""

    left: bool
    refused: int


class DerivedPurge(NamedTuple):
    """What a derived purge call did (`purge_derived`): the rows whose every delete ran,
    the head's last, and of those the rows with nothing left."""

    deleted: set[IdentityKey]
    confirmed: set[IdentityKey]


async def mutations_behind() -> bool:
    """True when a table of `MUTATION_TABLES` holds `MUTATIONS_AHEAD_PER_TABLE`
    unfinished mutations, any writer's: the caller defers its purges."""
    running = await store.unfinished_mutations()
    return any(n >= MUTATIONS_AHEAD_PER_TABLE for n in running.values())


def _groups(keys: Sequence[MemoryKey], identity: store.Identity) -> dict[str, list[str]]:
    """The keys by namespace; ValueError for a key of another identity."""
    out: dict[str, set[str]] = defaultdict(set)
    for ns, agent, user_id, session_id, key in keys:
        if (agent, user_id, session_id) != identity:
            raise ValueError("a purge takes the keys of its own identity only")
        out[ns].add(key)
    return {ns: sorted(ks) for ns, ks in sorted(out.items())}


def groups_of(identities: Sequence[IdentityKey]) -> list[tuple[store.Identity, list[str]]]:
    """The groups of one namespace's rows, as `purge_derived` runs them and the cascade
    counts them against its pass's budget: an identity's keys, at most `GROUP_KEYS` a
    group, in identity order."""
    by_identity: dict[store.Identity, set[str]] = defaultdict(set)
    for ident in identities:
        by_identity[store.writer_of(ident)].add(store.key_of(ident))
    groups: list[tuple[store.Identity, list[str]]] = []
    for identity, keys in sorted(by_identity.items()):
        names = sorted(keys)
        for start in range(0, len(names), store.GROUP_KEYS):
            groups.append((identity, names[start : start + store.GROUP_KEYS]))
    return groups


def _widths(
    ids: Mapping[str, Collection[str]], records: Mapping[str, Collection[str]]
) -> Callable[[str], tuple[int, int, int, int]]:
    def widths(key: str) -> tuple[int, int, int, int]:
        return (
            ch_params.rendered_width(key),
            ch_params.rendered_width(set_chunk_session_id(key)),
            sum(ch_params.rendered_width(i) for i in ids.get(key, ())),
            sum(ch_params.rendered_width(r) for r in records.get(key, ())),
        )

    return widths


async def purge_decisions(
    org: str,
    keys: Sequence[MemoryKey],
    *,
    cause: str,
    pass_id: str,
    vectors: Literal["now", "window"],
    due_by: datetime | None = None,
    saga: str = "",
    kept_there: Mapping[str, str] = NONE_KEPT,
    held_at: Mapping[str, int] | None = None,
    held_there: Mapping[str, int] | None = None,
) -> int:
    """Remove these extractor decisions with every version, under every `memory_id` the
    key ever held, and every derived copy. Another identity's key raises ValueError.
    Takes the rule-256 fence itself, per group, around its deletes only; a caller holds
    no fence (it would wait on itself). `vectors`: `window` joins the memory index's purge
    window, closed no later than `due_by`; `now` asks for the rebuild at the next audit.
    `saga`: the erasure whose receipt counts the content keys the purge deletes ('' for
    none). Idempotent. Answers the keys confirmed purged (edges written `deleted`); the
    caller calls again with the rest. A key's rows under the namespace's other name, where a
    labelled write stored the decision, go too (`purge_keys`' `both_names`), but for the
    keys of `kept_there`, whose row there a person or a process stands behind: that row
    stays, and the mark each key maps to, why it stays (`lineage.frozen_reason`, a
    restore whatever reason comes first), is written to `kept_by` of the `deleted` edges
    the confirm writes. The lineage worker's residue pass keeps a row whose restore is
    marked while it is served (`decision_residue`), which the row itself cannot show, and
    judges any other marked row from the row at each turn, purging it once nothing
    freezes it. `held_at` and `held_there`: the version of each key's head under the
    namespace's name and under its other name as the caller read and judged them, a key
    with none left out: the namespace's group deletes only while each head under either
    name still stands at that version or is gone, else HeadsMoved names the keys written
    since, whose rows and records under both names stay (`purge_keys`' `there_first`); a
    key whose head under the other name moves after that group's deletes keeps its rows
    there and is left unconfirmed (`_purge_other_name`)."""
    confirmed = await purge_keys(
        org,
        keys,
        identity=store.EXTRACTOR,
        lineage=True,
        cause=cause,
        pass_id=pass_id,
        vectors=vectors,
        due_by=due_by,
        saga=saga,
        both_names=True,
        kept_there=kept_there,
        held_at=held_at,
        held_there=held_there,
        there_first=held_there is not None,
    )
    return len(confirmed)


async def purge_other_name(
    org: str,
    keys: Sequence[MemoryKey],
    *,
    vectors: Literal["now", "window"],
    due_by: datetime | None = None,
    held_at: Mapping[str, int] | None = None,
) -> list[MemoryKey]:
    """The rows of these extractor decisions under each key's other name alone
    (`_purge_other_name`: the derived shadow, where a labelled write stored a decision),
    in groups of at most `GROUP_KEYS` keys: what a privacy removal's version plan takes
    there, the row the cascade found beside a key's row under the namespace's name and the
    memory versions of any row there, or the rows a purge of the namespace's name alone
    left there (`decision_residue`). The rows, records, edges and lineage links under the
    namespace's name stay the decision's, and no label is recorded: no edge is written. The
    org's cached answers and precedents that cite a key with rows there go first
    (`_drop_cited`). `held_at`: the version of each key's head there as its caller read
    and judged it; a group deletes a key's rows only while its head there still stands at
    that version or is gone (`_purge_other_name`), and a key whose head moved, a write
    since the read, is left out of its group, which runs without it, and is not answered.
    Answers the keys with nothing left there, a key with nothing there at once; the caller
    calls again with the rest."""
    confirmed: list[MemoryKey] = []
    for namespace, names in _groups(keys, store.EXTRACTOR).items():
        for start in range(0, len(names), store.GROUP_KEYS):
            group = names[start : start + store.GROUP_KEYS]
            with governance_journal.not_journalled("decision.purge"):
                done = await _purge_other_name(
                    org,
                    namespace,
                    store.EXTRACTOR,
                    group,
                    vectors=vectors,
                    due_by=due_by,
                    saga="",
                    tag="",
                    cited=True,
                    held_at=held_at,
                )
            confirmed += [(namespace, *store.EXTRACTOR, k) for k in done]
    return confirmed


class Stated(NamedTuple):
    """What a decision stated under the namespace's name (`stated_by_key`)."""

    statements: list[frozenset[str]]  # each record's statement, as decided and as proposed
    versions: list[int]  # the key's memory versions there


async def stated_by_key(org: str, key: MemoryKey) -> Stated:
    """Every record of the decision `key`, whatever its status, as the content hashes its
    statement can carry (`redaction_lineage.statement_hashes`), none for a stripped one,
    which states nothing (`decision_rederive.states_nothing`, as
    `decision_versions_read.versions` reads it), and the key's memory versions under the
    namespace's name: the texts a delete of the whole decision takes, read from what only
    its purge deletes. The tombstone of the delete's first phase closes the active record,
    which `decision_versions_read.versions` needs, and leaves these."""
    namespace, agent, user_id, session_id, memory_key = key
    writer = (agent, user_id, session_id)
    with decision_reads():
        ids = await records.writer_record_ids(org, namespace, SCHEMA_NAME, memory_key, writer)
        held = await records.key_records(org, namespace, memory_key, "", ids) if ids else []
        history = await records.writer_versions(org, namespace, [(*writer, memory_key)])
    return Stated(
        [
            frozenset(statement_hashes(r.record_json, SCHEMA_NAME))
            for r in held
            if not states_nothing(parse_record_json(r.record_json))
        ],
        sorted({v.version for v in history.get((*writer, memory_key), [])}),
    )


def own_forms(row: MemoryRow, statements: Iterable[Collection[str]]) -> set[str]:
    """The content hashes of the text `row` states, in either stage form: a person stands
    behind those words as decided and as proposed. The forms come from the row's own text,
    read whole (`decision_statement.stage_forms`), which no strip or rewrite of a record
    changes, and from each statement that holds the row's hash (each of `statements` is one
    version's forms, `VersionRead.statement_hashes`), for a text read cut."""
    sha = row_content_sha256(row)
    value = row.value
    forms: set[str] = set()
    if isinstance(value, str) and sha256_value(value) == sha:
        forms = {sha256_value(t) for t in stage_forms(value)}
    return {sha, *forms, *(h for held in statements if sha in held for h in held)}


class WholeTexts(NamedTuple):
    """What a delete of a whole decision takes from the history of a row kept under the
    key's other name (`whole_texts`), as `stating_under_other_name` reads them."""

    goes: set[str]  # the texts of the decision's records, in either stage form
    keeping: set[str]  # the kept row's own text, in either stage form
    scrubbed: list[int]  # the memory versions of the key the texts were read at


async def whole_texts(org: str, key: MemoryKey, row: MemoryRow) -> WholeTexts:
    """The texts a delete of the whole decision `key` takes from the history of `row`, the
    row a person or a process keeps under the key's other name, before its purge takes the
    namespace's name alone: each of its records' statements and each of its memory
    versions' texts under the namespace's name, read from what only that purge deletes
    (`stated_by_key`), less the row's own text in either form (`own_forms`)."""
    stated = await stated_by_key(org, key)
    goes = {h for forms in stated.statements for h in forms}
    return WholeTexts(goes, own_forms(row, stated.statements), stated.versions)


async def stating_under_other_name(
    org: str,
    key: MemoryKey,
    texts: Collection[str],
    *,
    scrubbed: Collection[int] = (),
    scrubbed_at: MemoryKey | None = None,
    keeping: Collection[str] = (),
    written_by: Collection[str] = (),
    every: bool = False,
) -> dict[int, str]:
    """The memory versions of the extractor's decision `key` under the key's other name
    (`proposal_review.other_name`: the derived shadow), not redacted, whose text is one of
    `texts` (content hashes), that of one of the memory versions `scrubbed` of
    `scrubbed_at` (`key` for None; a move's copy at its target, of the same writer) or
    that of a version one of the actors `written_by` wrote under either name of the key,
    or with `every` whatever their text, and none of `keeping`, each with its content hash
    (`store.versions_stating`): what a privacy removal's version plan takes there, or what
    the lineage worker takes from the history there of a row it keeps (`decision_residue`),
    in one read."""
    other = other_name((org, *key))[1:]
    at = key if scrubbed_at is None else scrubbed_at
    return await store.versions_stating(
        org,
        other,
        texts,
        scrubbed=scrubbed,
        scrubbed_in=at[0],
        scrubbed_key=at[4],
        keeping=keeping,
        written_by=written_by,
        every=every,
    )


async def redact_other_name(
    org: str,
    key: MemoryKey,
    texts: Collection[str],
    *,
    found: Mapping[int, str],
    scrubbed: Collection[int] = (),
    scrubbed_at: MemoryKey | None = None,
    keeping: Collection[str] = (),
    written_by: Collection[str] = (),
    every: bool = False,
    keep_requests: bool = False,
) -> Redaction:
    """The memory versions `found` of the extractor's decision `key` under the key's other
    name, the caller's read of `stating_under_other_name` for `texts`, `scrubbed` (of
    `scrubbed_at`), `keeping`, `written_by` and `every`, and the versions it wrote there
    since, redacted as `purge_versions` redacts a version under the namespace's name
    (`redact_decision_versions`), every other row and version there left: what a privacy
    removal takes there while that name holds a row it does not purge whole. The read runs
    again after the redaction, whose mutations finish before it returns, so a key whose
    redaction landed is clean in the same call. A version of `found` with no row in
    ClickHouse's history counts as left: under the Postgres authority a write returns once
    its commit is in, and its rows reach ClickHouse with the commit's publication, which
    the publication lanes may finish later (`insert_versions_over_heads`), so the caller's
    next call redacts it. `keep_requests`: the key's change requests stay
    (`curation.redact_version`)."""
    if not found:
        return Redaction(left=False, refused=0)
    out = await _redact_found(org, other_name((org, *key))[1:], found, keep_requests=keep_requests)
    left = await stating_under_other_name(
        org,
        key,
        texts,
        scrubbed=scrubbed,
        scrubbed_at=scrubbed_at,
        keeping=keeping,
        written_by=written_by,
        every=every,
    )
    return Redaction(left=bool(left) or out.unresolved > 0, refused=out.refused)


async def stating_under_own_name(
    org: str, key: MemoryKey, *, keeping: Collection[str], written_by: Collection[str]
) -> dict[int, str]:
    """The memory versions of the extractor's decision `key` under the namespace's name,
    not redacted, whose text one of the actors `written_by` wrote under either name of the
    key, and none of `keeping`, each with its content hash (`store.versions_stating`): what
    the extractor wrote of a row the lineage worker keeps there, where a move stored it
    back from the derived shadow (`decision_residue`), in one read."""
    return await store.versions_stating(org, key, (), keeping=keeping, written_by=written_by)


async def redact_own_name(
    org: str,
    key: MemoryKey,
    *,
    found: Mapping[int, str],
    keeping: Collection[str],
    written_by: Collection[str],
) -> Redaction:
    """The memory versions `found` of the extractor's decision `key` under the namespace's
    name, the caller's read of `stating_under_own_name`, redacted as `redact_other_name`
    redacts them under the other name, then read again: whether a version is left."""
    if not found:
        return Redaction(left=False, refused=0)
    out = await _redact_found(org, key, found)
    left = await stating_under_own_name(org, key, keeping=keeping, written_by=written_by)
    return Redaction(left=bool(left) or out.unresolved > 0, refused=out.refused)


async def _redact_found(
    org: str, at: MemoryKey, found: Mapping[int, str], *, keep_requests: bool = False
) -> _Redacted:
    """The memory versions `found` of the decision at `at` redacted for the removal of
    their source (`_redact_versions`, `keep_requests` as it takes it), by the cascade."""
    with pipeline_actor(CASCADE_ACTOR):
        return await _redact_versions(
            org,
            at,
            found,
            reason=SOURCE_REMOVAL_SCRUB_REASON,
            redacted_by=CASCADE_ACTOR,
            keep_requests=keep_requests,
        )


async def redact_kept_history(
    org: str,
    key: MemoryKey,
    row: MemoryRow,
    *,
    copy: MemoryRow | None = None,
    keep_requests: bool = False,
) -> Redaction:
    """The redaction, before a purge of the whole decision `key` takes the namespace's name
    alone, of the history of `row`, the row a person or a process keeps under the key's
    other name: each memory version there that states a text the purge takes, the
    decision's records' statements and its memory versions' texts, the row's own text
    kept in either stage form (`whole_texts`), redacted (`redact_other_name`). So no text
    of the decision but the words a person stands behind stays where no later erasure of
    it reaches. `copy`: the head of a copy that holds every record and memory version of
    the decision (a move's copy at its target), whose key the texts are read at in place
    of `key`'s, which the purge took: a history read there that lacks the copy's head
    version (under the Postgres authority, one its publication has not brought to
    ClickHouse yet) answers left. So does a read that finds no record statement and no
    memory version, whose texts cannot be read: nothing is known clean. The caller logs
    what the redaction refused as the row's live head (`Redaction.refused`), which only a
    head written there since the read can be. `keep_requests`: the key's change requests
    stay (`curation.redact_version`), for a move's purge to carry and delete."""
    at = key if copy is None else (str(copy.namespace), *key[1:4], str(copy.memory_key))
    texts = await whole_texts(org, at, row)
    unread = not texts.goes and not texts.scrubbed
    if unread or (copy is not None and int(copy.version) not in texts.scrubbed):
        return Redaction(left=True, refused=0)
    found = await stating_under_other_name(
        org, key, texts.goes, scrubbed=texts.scrubbed, scrubbed_at=at, keeping=texts.keeping
    )
    return await redact_other_name(
        org,
        key,
        texts.goes,
        found=found,
        scrubbed=texts.scrubbed,
        scrubbed_at=at,
        keeping=texts.keeping,
        keep_requests=keep_requests,
    )


async def erase_edges(org: str, keys: Sequence[MemoryKey]) -> list[MemoryKey]:
    """The `deleted` edges of the extractor's decisions `keys`, keys of an erasure's keep
    whose rows are gone from both names (the lineage worker's residue pass,
    `decision_residue`), deleted, each at the version read and every older one
    (`decision_sources.delete_at_read`), as an erasure that took both names leaves no edge
    of its keys. An edge that is not `deleted`, or one written since the read, is another
    incarnation's and stays. The edges it reads decide what it deletes, so it reads them,
    and reads back what is left, as decision reads at sequential consistency: an edge a
    replica that trails does not show would be left. Answers the keys none of whose
    `deleted` edges read is left."""
    if not keys:
        return []
    with decision_reads(), sequential_reads():
        read = await decision_sources.edges_of_decisions(org, list(keys))
        deleted = [e for edges in read.values() for e in edges if e.state == "deleted"]
        left = {k[:5] for k in await decision_sources.delete_at_read(org, deleted)}
    return [k for k in keys if k not in left]


async def mutations_running() -> bool:
    """True while a table of `MUTATION_TABLES` runs a mutation, any writer's: a purge
    sends none of its own there until it ends."""
    return bool(await store.unfinished_mutations())


async def purge_keys(
    org: str,
    keys: Sequence[MemoryKey],
    *,
    identity: store.Identity,
    lineage: bool,
    cause: str,
    pass_id: str,
    vectors: Literal["now", "window"],
    due_by: datetime | None = None,
    saga: str = "",
    tag: str = "",
    held_at: Mapping[str, int] | None = None,
    leased: Collection[str] = (),
    moved_to: str | None = None,
    renamed: Mapping[str, str] = NONE_MOVED,
    asks_in: str | None = None,
    asks_since: Mapping[str, int] = NO_STAMPS,
    asks_of: Mapping[str, Collection[str]] | None = None,
    with_ids: Mapping[str, Collection[str]] | None = None,
    both_names: bool = False,
    held_there: Mapping[str, int] | None = None,
    kept_there: Mapping[str, str] = NONE_KEPT,
    there_first: bool = False,
) -> list[MemoryKey]:
    """`purge_decisions` for the keys of `identity`: a key of another identity raises
    ValueError. `lineage` (the extractor's decisions, which alone have lineage edges and
    links) deletes a key's lineage links, then writes its edges `deleted` and queues the
    pages resting on it; without it a key is confirmed once its residue check finds
    nothing left, as the shared records a user erasure removes by their writer are.
    `tag`: what every mutation the purge sends carries, for its caller to find them by
    ('' for none). `held_at`: each key's head version its caller read under the key's
    review lease (a decision move); a group then prunes its names and runs its deletes
    only while each head of the group still stands at that version or is gone, read
    before the prune and again inside the fence that holds the keys' writes back, else
    HeadsMoved names the keys that moved and the group deletes nothing. `leased`: the
    memory ids whose review leases the caller holds, the purged keys' or others': the
    link set of a purged decision, or of one holding a link to it, is sent under such a
    lease, never by taking it again. `moved_to`: the namespace that holds each purged
    decision once its rows here are gone, where a link another decision holds to one of
    them names it again rather than being dropped (`decision_lineage_links.erase_purged`),
    at the key `renamed` names for it there (its own for none: a narrowing's move writes a
    decision under its list origin). `asks_in`: a namespace in which a group runs its
    ClickHouse deletes only while it holds every change request of its keys' ids written at
    a version newer than the key's stamp `asks_since` holds (a move's, drawn before its
    copy, or the one a carry of the key's requests out of this namespace drew before it
    landed (`request_stamp`); 0 for a key it leaves out, for every one), else AsksLeft names
    the keys it lacks one of (`_asks_held`): the one a decision move carries the keys to,
    or, for the removal of a move's copy, the one the decision stays in. `asks_of`: the
    memory ids whose requests count for each key it names, in place of those the key holds
    (a key it leaves out counts its own): a copy's decision's every id, at a key that also
    holds other decisions' leftovers or whose copy holds only some of its ids, so a carry
    that raises the decision's stamp stands for each id a later key counts from it.
    `with_ids`: memory ids the caller found at each key beyond those its versions and head
    hold, as records and edges keep them once a retention window took the versions
    (`_purge_group`). `both_names`: a key whose rows under the namespace's name read clean
    then loses its rows under the key's other name (`_purge_other_name`), and is confirmed
    only once neither name holds any but a row `kept_there` keeps; the purge of the records
    a user erasure finds under the name that holds each leaves them. `held_there`: with
    `both_names`, the version of the newest row under each key's other name its caller read
    (a decision move's source side; none for a key with no row there), at which the purge
    there finds that row or deletes nothing there and leaves the key unconfirmed, for the
    caller to judge the row again: checked before the prune and again inside the fence
    there, which holds the key's writes back whether or not the caller holds its review
    lease. `kept_there`: with `both_names`, the keys whose row under the other name a person
    or a process stands behind, which stays (a decision move's source side, a delete of the
    cascade or the expiry under such a row), each mapped to why (`lineage.frozen_reason`,
    `RESTORED` for a person's restore whatever reason comes first, `AUTHOR_UNREAD` for a row
    whose author was not read): confirmed once the namespace's name reads clean, so their
    edges read `deleted` while that row stands, each carrying that mark in `kept_by`
    (`_confirm`), under an erasure cause too, for the lineage worker's residue pass to find
    the row left there, where the confirm of an erasure deletes every edge of every other
    key. `there_first`: with `held_there`, the namespace's group checks the heads under the
    other name too, where it checks `held_at`'s, so a key written there since its caller's
    read keeps every row and record under both names, HeadsMoved naming it (a speaker
    erasure's judgement, which judges such a key again from its rows); without it only the
    steps there check them. Answers the keys confirmed."""
    if vectors not in ("now", "window"):
        raise ValueError(f"vectors is 'now' or 'window', not {vectors!r}")
    # An erasure's confirm deletes every edge of its keys, labels too, once it took both
    # names but for a row `kept_there` keeps, and no count takes the `deleted` edges a
    # decision move writes.
    labels = lineage and cause != MOVED_CAUSE
    erased = cause == ERASURE_CAUSE and both_names
    confirmed: list[MemoryKey] = []
    for namespace, names in _groups(keys, identity).items():
        for start in range(0, len(names), store.GROUP_KEYS):
            group = names[start : start + store.GROUP_KEYS]
            head_ids: dict[str, str] = {}
            with governance_journal.not_journalled("decision.purge"):
                done = await _purge_group(
                    org,
                    namespace,
                    identity,
                    group,
                    labels=labels and (not erased or any(k in kept_there for k in group)),
                    vectors=vectors,
                    due_by=due_by,
                    saga=saga,
                    tag=tag,
                    head_ids=head_ids,
                    held_at=held_at,
                    held_there=held_there if there_first else None,
                    with_ids=with_ids,
                    asks_in=asks_in,
                    asks_since=asks_since,
                    asks_of=asks_of,
                )
                if both_names and (there := [k for k in done if k not in kept_there]):
                    gone = await _purge_other_name(
                        org,
                        namespace,
                        identity,
                        there,
                        vectors=vectors,
                        due_by=due_by,
                        saga=saga,
                        tag=tag,
                        held_at=held_there,
                    )
                    done = [k for k in done if k in kept_there or k in gone]
                if done and lineage:
                    done = await decision_lineage_links.erase_purged(
                        org,
                        namespace,
                        done,
                        head_ids,
                        leased=leased,
                        moved_to=moved_to,
                        renamed=renamed,
                    )
                    if done:
                        done = [
                            k
                            for kept_by, part in _by_mark(done, kept_there)
                            for k in await _confirm(
                                org,
                                [(namespace, *identity, k) for k in part],
                                cause=cause,
                                pass_id=pass_id,
                                kept_by=kept_by,
                                left_there=bool(kept_by) or not both_names,
                            )
                        ]
                    if done:
                        await _focus_resting(org, namespace, done)
            confirmed += [(namespace, *identity, k) for k in done]
    return confirmed


async def settle_versions(org: str, key: MemoryKey, plan: VersionPlan, *, row: object) -> None:
    """The steps of `plan` for the extractor's decision `key` that delete nothing from the
    mutation tables (`mutations_behind`), so they run while those tables are behind, while
    a version stays (`plan.current` set); the caller holds the decision's review lease,
    then runs `purge_versions` and writes the plan's edges. The kept versions are
    restamped first, without the people fields their removed author's source gave them
    (the erasure form, which keeps a copy of the new row at each record's first version
    and deletes their other lower rows), marked `source_gone` once no live source is
    left, or the mark taken off one a live source supports again, and the versions the
    remaining sources state again (`plan.rederived`) are stripped of their texts and
    those people fields, the same way; then the settle
    (`decision_current.retire_versions`) tombstones the retired versions, gives each
    purged version an empty interval (an active one superseded), makes the latest said of
    the rest the active record, its revision above the ordinal read while the purged
    versions' records still stand, and moves the memory row to it (an empty row for a
    stripped one); then the people tags the row holds that the current version does not
    hold leave it. So neither the row nor a read about any time states a version that
    goes, and each step is one a replay finds settled: the plan reads the tags off the
    row, so a replay after the restamp still finds them. A record or row moved since the
    plan's read raises PreconditionFailedError, and the next pass plans again. The
    settle's audit row carries the label of `row`, the decision's head the caller read,
    since a pass that reads heads without noting them leaves no note for it to take."""
    namespace, memory_key = key[0], key[4]
    await _restamp_kept(org, namespace, memory_key, plan)
    current = await decision_current.retire_versions(
        org,
        namespace,
        memory_key,
        plan.retired,
        move_row=plan.move_row,
        purging=plan.purged,
        row=row,
    )
    if current is None:
        raise PreconditionFailedError(f"decision {memory_key!r} holds no version to keep")
    if plan.stale_tags:
        await clear_tags(org, key, plan.stale_tags)


async def purge_versions(org: str, key: MemoryKey, plan: VersionPlan) -> None:
    """The deletes of `plan` for the extractor's decision `key`, once `settle_versions`
    moved its row off what goes: the memory versions that held only the text of a version
    that goes are redacted, which mutates `memory_versions`, then those versions' records
    and the proposals a removed source stated are deleted. The records go after the
    redaction, so a replay still reads the memory versions to redact. A row's head that
    still serves a version to redact (one written since the plan's read) raises
    PreconditionFailedError, with no record deleted, and the next pass plans again."""
    namespace, memory_key = key[0], key[4]
    # The redactions' removal records name the cascade; the row move before them stays the
    # extractor's own write, which no frozen rule reads as a person's edit.
    with pipeline_actor(CASCADE_ACTOR):
        left = await redact_decision_versions(
            org, key, plan.scrub, reason=SOURCE_REMOVAL_SCRUB_REASON, redacted_by=CASCADE_ACTOR
        )
    if left:
        raise PreconditionFailedError(f"decision {memory_key!r} serves a version to purge")
    with governance_journal.not_journalled("decision.purge"):
        if plan.purged:
            await purge_kind_records(org, namespace, memory_key, plan.purged, (SCHEMA_NAME,))
            # A delete moves no write mark: a record read answered before it is not reused.
            await namespace_write_marks.bump(org, namespace, "record")
        await store.delete_proposals(org, key, plan.proposals)


async def _restamp_kept(org: str, namespace: str, memory_key: str, plan: VersionPlan) -> None:
    """The kept versions' records without the people fields their removed author's source
    gave them, and the stripped ones without their texts too (`stripped`), in the erasure
    form, which keeps a copy of each new row at the version its record was first written
    at and deletes their other lower rows and the conflict rows holding the emptied people
    (all that name the record when an emptied field holds a value no person key reaches: a
    due date, or a person or group named without keys, and when a record is stripped),
    and marked `source_gone` once no live source supports them, or the mark taken off one
    a live source supports again, by an insert alone when only the mark changes, so their
    record-time history stays; each over the version read, and one that moved raises."""
    steps = (*plan.restamped, *plan.rederived)
    if not steps:
        return
    stored = await decision_current.held_versions(org, namespace, memory_key)
    held = {r.record_id: r for r in stored}
    scrubbed: dict[str, RecordChange] = {}
    marked: dict[str, RecordChange] = {}
    cleared: list[tuple[People, tuple[str, ...]]] = []
    for step in steps:
        r = held.get(step.record_id)
        if r is None:
            continue
        record = parse_record_json(r.record_json)
        if step.action == "rederive":
            emptied = stripped(record, step.cleared)
        else:
            emptied = without_fields(record, step.cleared)
        kept = {**emptied, "source_gone": True} if step.source_gone else emptied
        if step.source_back:
            kept = {k: v for k, v in kept.items() if k != "source_gone"}
        if _valued(kept) == _valued(record):
            continue
        if _valued(emptied) == _valued(record):
            marked[step.record_id] = RecordChange(kept, read_version=r.version)
        else:
            scrubbed[step.record_id] = RecordChange(kept, read_version=r.version)
            cleared.append((read_people(record, writer_agent=EXTRACTOR_AGENT), step.cleared))
    # A stripped record's conflict rows go whole: they held its texts.
    whole = any(s.action == "rederive" and s.record_id in scrubbed for s in steps)
    person_keys = (
        None
        if whole or any(keyless(people, fields) for people, fields in cleared)
        else [k for people, fields in cleared for k in field_keys(people, fields)]
    )
    for changes, scrub in ((scrubbed, True), (marked, False)):
        if not changes:
            continue
        with governance_journal.not_journalled("decision.purge"):
            landed = await restamp_records(
                org,
                namespace,
                SCHEMA_NAME,
                memory_key,
                changes,
                scrub=scrub,
                conflict_keys=person_keys if scrub else None,
            )
        if landed < len(changes):
            raise PreconditionFailedError(
                f"decision {memory_key!r} changed while its versions were kept"
            )


def _valued(record: Mapping[str, Any]) -> dict[str, Any]:
    """`record`'s keys that hold a value: an absent key and an emptied one read alike."""
    return {k: v for k, v in record.items() if v is not None}


async def redact_decision_versions(
    org: str, key: MemoryKey, versions: Collection[int], *, reason: str, redacted_by: str
) -> int:
    """Redact each of the memory `versions` of the decision `key` as `memory.redact` leaves
    a version, past any lock (an erasure step), purging only the typed records that state
    its text (`stated_only`): the caller judged each record of the decision by its own
    texts and keeps the others as written. A version gone or already redacted is left as
    it is. Answers the versions refused as the row's live head, which only a head written
    since the caller's read can be: the caller runs it again."""
    out = await _redact_versions(org, key, versions, reason=reason, redacted_by=redacted_by)
    return out.refused


class _Redacted(NamedTuple):
    """What `_redact_versions` left: the versions refused as the row's live head, and
    those with no row in ClickHouse's history (`store.version_ids`), which it could not
    name."""

    refused: int
    unresolved: int


async def _redact_versions(
    org: str,
    key: MemoryKey,
    versions: Collection[int],
    *,
    reason: str,
    redacted_by: str,
    keep_requests: bool = False,
) -> _Redacted:
    """`redact_decision_versions`, answering the versions it could not name too;
    `keep_requests` as `curation.redact_version` takes it."""
    wanted = sorted(set(versions))
    if not wanted:
        return _Redacted(0, 0)
    with decision_reads():
        memory_ids = await store.version_ids(org, [(key, v) for v in wanted])
    left = 0
    for (_key, version), memory_id in sorted(memory_ids.items()):
        # A decision statement: a version it reads as absent or redacted is left as it is.
        with decision_reads():
            target = await find_history_target(org, memory_id, version)
        if target is None or target.redacted_at is not None:
            continue
        out = await curation.redact_version(
            org,
            target,
            version,
            memory_id=memory_id,
            reason=reason,
            redacted_by=redacted_by,
            gated=False,
            stated_only=True,
            keep_requests=keep_requests,
        )
        left += bool(out.refused_head)
    return _Redacted(left, len(wanted) - len(memory_ids))


async def clear_people(org: str, key: MemoryKey, person_keys: Collection[str]) -> int:
    """The person's people tags out of every live row of the decision's key (`_untag`),
    under either name of its namespace: a labelled write stores a row, a person's kept
    version among them, in the derived shadow with its tags. Answers the rows written."""
    # A decision statement: a row it misses keeps the person's tags.
    with decision_reads():
        idents = await store.tagged_heads(org, key[0], [key[4]], sorted(person_keys))
    return await _untag(idents, key_tags(sorted(set(person_keys))))


async def clear_tags(org: str, key: MemoryKey, tags: Collection[str]) -> int:
    """`tags` out of the row of the decision's writer at `key` alone (`_untag`), which
    another writer's row at the key keeps. Answers the rows written."""
    return await _untag([(org, *key)], tags)


async def _untag(idents: Sequence[IdentityKey], tags: Collection[str]) -> int:
    """`tags` out of each live row of `idents` that holds one: one memory version over its
    head with the head's content and said time, so no decision version is added. Under
    the Postgres authority a head written since its read answers a contention, and the
    heads are read and written again. Answers the rows written."""
    gone = set(tags)
    if not idents or not gone:
        return 0
    version = next_version()
    for _ in range(settings.pg_admission_rounds):
        # A decision statement: a head it misses keeps the tags.
        with decision_reads():
            heads = await memory_rows_by_identity_keys(idents, sequential=True)
        rows, read = [], []
        for ident in idents:
            head = heads.get(ident)
            if head is None or gone.isdisjoint(head.tags or ()):
                continue
            kept = [t for t in head.tags or () if t not in gone]
            rows.append(
                build_memory_version_row(head, version=version_over(head, version), tags=kept)
            )
            read.append(head)
        try:
            await insert_versions_over_heads(rows, read)
            return len(rows)
        except AdmissionContendedError:
            continue
    raise AdmissionContendedError("a kept decision's heads kept changing")


async def purge_key_derived(
    org: str,
    namespace: str,
    identities: Sequence[IdentityKey],
    *,
    kept: Collection[IdentityKey],
) -> None:
    """Once per derived purge (`decision_cascade_acts.purge_derived_of`), before its
    per-name calls (`purge_derived`): what a write or an ask records beside these rows, of
    either name of `namespace` (`naming.key_names`), under the namespace's name whichever
    name holds the row, and names no writer or only its identity. `kept`: the other rows at
    their keys under either name, which stay. The cached answers and precedents citing a key
    of these rows, the learning candidates and procedure runs at the keys no row of `kept`
    holds, which are taken whole, and the suggestions of the rows at the other keys whose
    identity no row of `kept` has (`store.delete_key_derived`). Nothing starts once the pass
    is asked to stop."""
    if not identities or pass_context.stop_requested():
        return
    cited = {store.key_of(i) for i in identities}
    whole = cited - {store.key_of(i) for i in kept}
    side = {store.writer_key_of(i) for i in kept}
    # A suggestion names its row's identity and key, not the name that holds the row.
    partial = {
        row
        for i in identities
        if store.key_of(i) not in whole and (row := store.writer_key_of(i)) not in side
    }
    with governance_journal.not_journalled("decision.purge"):
        await store.delete_key_derived(
            org, target_of(namespace), sorted(whole), sorted(partial), cited=sorted(cited)
        )


async def purge_derived(
    org: str,
    namespace: str,
    identities: Sequence[IdentityKey],
    *,
    kept: Collection[IdentityKey],
    cause: str,
    pass_id: str,
    due_by: datetime,
) -> DerivedPurge:
    """Remove these rows of `namespace`, any writer's, with every version, under every
    `memory_id` each ever held, and every copy. `kept`: the other rows at their keys under
    either name of `namespace` (`naming.key_names`), which stay. The key tables and
    suggestions go before, once for both names (`purge_key_derived`). Then by the steps of
    `purge_decisions`' groups, one identity's keys a group: the ids and records read first;
    inside the forget fence, the Postgres authority's rows, the wait for the namespace's
    content sends, then every lightweight delete of `DERIVED_PURGE_TABLES`, a statement
    that binds part of a writer's identity leaving a key where a kept row shares it: a row
    of `kept` under `namespace` for the row's copies, the transcript chunk links included
    (a labelled capture stores them in the derived shadow), and one under either name for
    the procedure runs and corrections, which a write records under the namespace's name
    whichever name holds the row; then the residue check. Then, once for every group's
    rows left, the mutations (`_send_mutations`). Vectors join the memory index's purge
    window, closed no later than `due_by`. The cached answers and precedents citing the
    rows' keys went in the key step, under the namespace's name, where an ask stores them.
    A group that fails is logged and noted and left for the next pass; once the pass is
    asked to stop, no further group starts. Answers the rows whose deletes ran and those
    with nothing left (`DerivedPurge`). No content refusal is recorded, and no edge is
    written."""
    if not identities or pass_context.stop_requested():
        return DerivedPurge(set(), set())
    others = [store.writer_key_of(i) for i in kept if i[1] == namespace]
    side = sorted({store.writer_key_of(i) for i in kept})
    confirmed: set[IdentityKey] = set()
    mutations: dict[KeyInNamespace, set[str]] = {}
    for identity, group in groups_of(identities):
        if pass_context.stop_requested():
            break  # the rest are found again by the next pass
        try:
            with governance_journal.not_journalled("decision.purge"):
                ready = await _purge_group(
                    org,
                    namespace,
                    identity,
                    group,
                    derived=True,
                    kept=others,
                    side_kept=side,
                    vectors="window",
                    due_by=due_by,
                    mutations=mutations,
                )
        except Exception as e:  # noqa: BLE001 — one writer's rows must not keep the others back
            log.warning("decision purge: a writer's derived rows kept: %s", type(e).__name__)
            pass_context.note_failure(e, "purge_derived")
            continue
        confirmed.update((org, namespace, *identity, k) for k in ready)
    left = {row: ids for row, ids in mutations.items() if (org, namespace, *row) not in confirmed}
    await _send_mutations(org, namespace, left)
    log.info(
        "decision purge: %d of %d derived rows purged for %s (pass %s)",
        len(confirmed),
        len(identities),
        cause,
        pass_id,
    )
    return DerivedPurge({(org, namespace, *row) for row in mutations}, confirmed)


async def derived_identities(
    org: str, namespace: str, keys: Sequence[str]
) -> dict[IdentityKey, store.Held]:
    """Every identity holding a row at `keys` and when it last wrote one
    (`store.identities_at`, the history and the promoted rows included), and under
    Postgres the authority's memory and shared heads, which a send may not have landed
    yet: the later write and a memory head's id count. A promoted row names no id: its
    own is no memory row's. The memory rows and heads are read under both names of
    `namespace` (`naming.key_names`): a labelled write stores its row in the derived
    shadow, and the edge that names its key under the namespace's name. A promoted row
    is the namespace's alone, since no labelled row is promoted. Each identity under each
    name says whether its head there is a move's tombstone (`Held.moved`), the
    authority's head deciding under Postgres."""
    found = await store.identities_at(org, namespace, keys)
    if pg.enabled():
        for name in key_names(namespace):
            heads = await pg_memory.identities_at_keys(org, name, keys)
            for agent, user_id, session_id, key, written_at, memory_id, moved in heads:
                ident = (org, name, agent, user_id, session_id, key)
                _hold(found, ident, written_at, memory_id, moved=moved)
        promoted = await pg_shared.promoted_heads(org, namespace, keys)
        for key, head in promoted.items():
            _hold(found, (org, namespace, *store.SHARED, key), head.promoted_at, "", moved=False)
    return found


def _hold(
    found: dict[IdentityKey, store.Held],
    ident: IdentityKey,
    written_at: datetime | None,
    memory_id: str,
    *,
    moved: bool,
) -> None:
    """Fold an authority head into `found`: the later write time, the head's id, and
    whether the head is a move's tombstone."""
    held = found.get(ident)
    times = [as_aware_utc(written_at)] if written_at is not None else []
    if held is not None:
        times.append(held.written_at)
    found[ident] = store.Held(
        max(times, default=UNIX_EPOCH), memory_id or (held.memory_id if held else ""), moved
    )


async def _purge_group(
    org: str,
    namespace: str,
    identity: store.Identity,
    group: list[str],
    *,
    labels: bool = False,
    derived: bool = False,
    kept: Collection[KeyInNamespace] = (),
    side_kept: Collection[KeyInNamespace] | None = None,
    vectors: Literal["now", "window"],
    due_by: datetime | None,
    mutations: dict[KeyInNamespace, set[str]] | None = None,
    saga: str = "",
    tag: str = "",
    head_ids: dict[str, str] | None = None,
    held_at: Mapping[str, int] | None = None,
    held_there: Mapping[str, int] | None = None,
    with_ids: Mapping[str, Collection[str]] | None = None,
    asks_in: str | None = None,
    asks_since: Mapping[str, int] = NO_STAMPS,
    asks_of: Mapping[str, Collection[str]] | None = None,
) -> list[str]:
    """The group's deletes, then its residue check: the keys with nothing left. The
    extractor's decision records, or with `derived` the identity's records of any schema and
    the tables only a derived row fills. `labels`: the label of each head read inside the
    fence is recorded on its key's edges (`_record_labels`). `kept`: the rows at the keys that
    stay. `side_kept`: with `derived`, those under either name, which keep what they share
    of the procedure runs and corrections, taken under the namespace's name (`kept` when
    None). `mutations`: the call's rows, each with every id it held, which the group's join
    once its deletes ran, for the call to send their mutations once (`_send_mutations`);
    without it the group sends its own inside its fence, each carrying `tag`. `saga`: the
    erasure whose receipt counts the content keys the deletes take ('' for none).
    `head_ids`: filled with the id of each key's newest row as read before any delete, which
    names its review lease. `held_at`: the head version of each key its caller read under
    the key's review lease, which the group checks before it prunes the names its rows hold
    and again inside the fence before its deletes (`_unmoved`). `held_there`: the version
    of the newest row under each key's other name its caller read, checked with `held_at`,
    so a key written there since keeps its rows here too. `with_ids`: memory ids the
    caller found at each key beyond those its versions and head hold, taken with the key,
    and then counted by the residue check in every table a delete by id takes
    (`store.BY_ID_TABLES`); an id a row of the namespace at another key holds is left out of
    every step by id, so that decision keeps what its id names, unless a head of the group's
    keys holds it (`_own_ids`). `asks_in`: the namespace that must hold every change
    request of the keys' ids written since the key's stamp in `asks_since`, or of the ids
    `asks_of` names for each key in their place, before the ClickHouse deletes run
    (`_asks_held`)."""
    identities = [(org, namespace, *identity, k) for k in group]
    # Each judged head, under either name, with the version its caller read; None where
    # it read none.
    judged = {
        i: versions.get(store.key_of(i))
        for idents, versions in (
            (identities, held_at),
            ([other_name(i) for i in identities], held_there),
        )
        if versions is not None
        for i in idents
    }
    schemas = None if derived else (SCHEMA_NAME,)
    # 1: every id each key ever held, read before any delete, on every call
    with decision_reads():
        heads = await memory_rows_by_identity_keys(
            identities, sequential=True, include_tombstoned=True
        )
    if head_ids is not None:
        head_ids.update((store.key_of(ident), str(row.memory_id)) for ident, row in heads.items())
    ids, records = await _held_ids(
        org, namespace, identity, group, heads, derived=derived, schemas=schemas
    )
    if with_ids is not None:
        here = {str(row.memory_id) for row in heads.values()}
        ids = await _own_ids(org, namespace, group, ids, with_ids, here)
    shared = await store.shared_keys(org, namespace, group, identity=identity)
    rows = _rows(org, namespace, [(*identity, k) for k in group])
    # The group's keys in parts whose keys, ids and record ids each fit one form field;
    # the deletes and the residue check bind one part at a time.
    parts = list(ch_params.chunks_multi(group, widths=_widths(ids, records)))
    # The content sends left once the authority's deletes ran.
    sends: list[content_deliveries.InFlight] = []
    # Whether the heads are gone, under Postgres once the authority's deletes ran, else
    # once the group's: a later call's read finds none to announce.
    taken = False
    read = {i for held in ids.values() for i in held}

    async def deletes(uncertain: Uncertain) -> None:
        nonlocal parts, sends, taken
        await _unmoved(judged)
        if labels:
            await _record_labels(org, identities, uncertain)
        # A write since the prune, which the fence now holds back, may add a name.
        names.update(await _names_held(org, namespace, identity, parts, ids))
        if pg.enabled():  # 3: the authority first; nothing is sent to ClickHouse yet
            # The fence holds back no Postgres write: the judged heads are checked again
            # in the transaction that deletes, under their locks.
            await pg_memory.delete_pg_memory_keys(
                org,
                [(namespace, i) for k in group for i in ids.get(k, ())],
                rows=rows,
                saga=saga,
                judged=sorted(judged),
                check=lambda at: _moved_from(at, judged),
            )
            taken = True
            sends = await _record_heads_and_sends(
                org,
                namespace,
                identity,
                group,
                records,
                schemas=schemas,
                only_read=held_at is not None,
            )
            parts = list(ch_params.chunks_multi(group, widths=_widths(ids, records)))
            if asks_in is not None and sends:
                # A request still on its way may land after the check below and go with the
                # deletes, uncarried: the group answers unconfirmed, and the next call waits
                # and checks again.
                log.info(
                    "decision purge: %d content sends of namespace %s (org %s) may still "
                    "land; the group checks its change requests at the next call",
                    len(sends),
                    namespace,
                    org,
                )
                return
        if asks_in is not None:
            await _asks_held(org, namespace, asks_in, ids, since=asks_since, of=asks_of)
        uncertain(True)
        await _delete(
            org,
            namespace,
            identity,
            parts,
            ids,
            records,
            shared,
            vectors=vectors,
            due_by=due_by,
            derived=derived,
            kept=kept,
            side_kept=kept if side_kept is None else side_kept,
            only_read=held_at is not None,
        )
        taken = True
        await _group_mutations(org, namespace, identity, group, ids, mutations=mutations, tag=tag)
        uncertain(False)

    await _projections_landed(org, namespace)
    # Before the prune too: a group whose heads moved keeps the names they hold.
    await _unmoved(judged)
    names = await _names_held(org, namespace, identity, parts, ids)
    await _prune_names(org, namespace, names, read)
    try:
        fenced = await _fenced(org, namespace, rows, deletes, waiting="the group")
    finally:
        # On the call whose deletes took the heads, however it ends (a check that stops a
        # move's purge, `AsksLeft`, or one that fails, included), whether or not it confirms.
        if taken:
            await _downgrade_and_announce(org, namespace, group, heads.values())
    if not fenced or (asks_in is not None and sends):
        return []
    return await _after_deletes(
        org,
        namespace,
        identity,
        parts,
        ids,
        identities,
        names=names,
        read=read,
        sends=sends,
        schemas=schemas,
        by_id=with_ids is not None,
    )


async def _after_deletes(
    org: str,
    namespace: str,
    identity: store.Identity,
    parts: Sequence[list[str]],
    ids: Mapping[str, Collection[str]],
    identities: Sequence[IdentityKey],
    *,
    names: Collection[str],
    read: Collection[str],
    sends: Sequence[content_deliveries.InFlight],
    schemas: Sequence[str] | None,
    by_id: bool,
) -> list[str]:
    """A group's steps once its deletes ran: the names its rows held pruned again, then,
    with no content send left, its residue check (`_clean`): the keys with nothing left."""
    if names:
        # Again once the rows are gone: a purge of other keys beside this one, whose prune
        # ran while these rows held its names, left them to this one.
        await _projections_landed(org, namespace)
        await _prune_names(org, namespace, names, read)
    if sends:
        # The next call deletes by key what such a send landed, then confirms.
        log.info(
            "decision purge: %d content sends of namespace %s (org %s) may still land; the "
            "group waits for the next call",
            len(sends),
            namespace,
            org,
        )
        return []
    return await _clean(
        org, namespace, identity, parts, ids, identities, schemas=schemas, by_id=by_id
    )


async def _purge_other_name(
    org: str,
    namespace: str,
    identity: store.Identity,
    keys: list[str],
    *,
    vectors: Literal["now", "window"],
    due_by: datetime | None,
    saga: str,
    tag: str,
    cited: bool = False,
    held_at: Mapping[str, int] | None = None,
) -> list[str]:
    """Of `keys`, whose rows under `namespace` read clean, those with nothing left under the
    key's other name either (`proposal_review.other_name`: the derived shadow, where a
    labelled write stored a decision with its identity and id, leaving a tombstone here).
    The residue check there finds the keys it holds rows of, and only those take the
    group's steps there, with no label recorded: where the purge records one, this call's
    fence under `namespace` recorded each key's label before any delete, reading the head
    under the other name where the namespace held none, so the label outlives the rows it
    was read from. A key whose rows there are not all gone yet is the caller's next
    call's. `cited`: before the group's steps there, the org's cached answers and
    precedents that cite a key with rows there go (`_drop_cited`), for a caller whose
    purge under `namespace` deletes none of them. `held_at`: the version of each key's
    newest row there its caller read (none for a key with no row read), checked before the
    group's prune and again inside its fence (`_unmoved`): a key whose newest row there
    stands at another version, a write since the read, leaves the group, keeps its rows
    there and is not answered."""
    others = [other_name((org, namespace, *identity, k)) for k in keys]
    other = others[0][1]
    parts = list(ch_params.chunks_multi(keys, widths=_widths({}, {})))
    clean = set(await _clean(org, other, identity, parts, {}, others, schemas=(SCHEMA_NAME,)))
    held = [k for k in keys if k not in clean]
    if not held:
        return keys
    if cited:
        await _drop_cited(org, namespace, held)
    gone: set[str] = set()
    while held:
        try:
            gone = set(
                await _purge_group(
                    org,
                    other,
                    identity,
                    held,
                    vectors=vectors,
                    due_by=due_by,
                    saga=saga,
                    tag=tag,
                    held_at=held_at,
                )
            )
            break
        except HeadsMoved as e:
            held = [k for k in held if k not in e.keys]
    return [k for k in keys if k in clean or k in gone]


async def _drop_cited(org: str, namespace: str, keys: Sequence[str]) -> None:
    """The org's cached code answers and ask precedents that cite any of `keys`, as
    `memory.redact` deletes them (`redaction.delete_code_answers_by_key`,
    `redaction.delete_ask_precedents_by_key`): an ask of `namespace` is served the row
    under a key's other name, and its answer may quote it. A delete that fails leaves the
    rows there for the caller's next call, which deletes these again."""
    with decision_reads():
        for key in keys:
            await redaction.delete_code_answers_by_key(org, key, namespace=namespace)
            await redaction.delete_ask_precedents_by_key(org, key, namespace=namespace)


async def _group_mutations(
    org: str,
    namespace: str,
    identity: store.Identity,
    group: list[str],
    ids: Mapping[str, set[str]],
    *,
    mutations: dict[KeyInNamespace, set[str]] | None,
    tag: str,
) -> None:
    """The mutations of the group's rows once its deletes ran, each with every id it held:
    sent inside the fence, each carrying `tag`, or with `mutations` joined to the call's
    rows, for the call to send once (`_send_mutations`)."""
    deleted = {(*identity, k): ids.get(k, set()) for k in group}
    if mutations is None:
        await store.send_mutations(org, namespace, deleted, tag=tag)
    else:
        mutations.update(deleted)


async def _record_labels(org: str, identities: Sequence[IdentityKey], uncertain: Uncertain) -> None:
    """Inside the fence, which holds the keys' writes back until the deletes, and which
    two purge calls of one key take one at a time (the cascade's and a rederive's take no
    per-key lock): the heads read, under both names (`_label_heads`), and each one's label
    (`lineage.purged_label`) recorded on its key's edges, which the key's `deleted` edges
    keep (`decision_sources.record_purged_labels`). An edge records its label joined with
    the head's, so no record loosens a known label: a later call's fence finds the rows an
    earlier call's deletes took gone, and may read a later incarnation, whose id takes no
    label on the earlier one's edges. A key with no head under either name keeps what was
    recorded. Its writes are marked uncertain on the fence block's mark while each runs
    (`uncertain`), so a write cut on the client leaves the fence held to its TTL, and no
    later call's record runs while it may still commit; a read that fails leaves nothing
    marked, and the fence is released. Edges that rewrites keep taking from the record
    raise PreconditionFailedError, and the group deletes nothing."""
    with decision_reads():
        heads = await memory_rows_by_identity_keys(
            identities, sequential=True, include_tombstoned=True
        )
    found = await _label_heads(identities, heads)
    if found:
        await decision_sources.record_purged_labels(
            org,
            {ident[1:]: (str(row.memory_id), purged_label(row)) for ident, row in found.items()},
            uncertain=uncertain,
        )


async def _label_heads(
    identities: Sequence[IdentityKey], heads: Mapping[IdentityKey, MemoryRow]
) -> dict[IdentityKey, MemoryRow]:
    """The head each key's label is read from, by the key's identity: its newest row
    under the namespace's name (`heads`), or for a key with none there, its newest row
    under the key's other name, where a move stored it (`heads_under_other_name`). The
    memory retention window takes each row by the window of its own name, so it may
    remove the tombstone a move left here while the row the move stored stays."""
    missing = [ident for ident in identities if ident not in heads]
    if not missing:
        return dict(heads)
    return {**heads, **await heads_under_other_name(missing)}


async def heads_under_other_name(
    identities: Sequence[IdentityKey],
) -> dict[IdentityKey, MemoryRow]:
    """Each key's newest row under the key's other name (`rows_under_other_name`) that is
    not itself a move's tombstone (`labels.left_by_a_move`, left by a move back under the
    first name): such a row stands for no row, since the key lives on under the first
    name, and the tombstone holds nothing of it."""
    found = await rows_under_other_name(identities)
    return {ident: row for ident, row in found.items() if not left_by_a_move(row)}


async def rows_under_other_name(
    identities: Sequence[IdentityKey],
) -> dict[IdentityKey, MemoryRow]:
    """Each key's newest row under the key's other name (`proposal_review.other_name`:
    the derived shadow, where a labelled write stored a decision with its identity and
    id), tombstoned or not, a move's tombstone too, by the key's identity in
    `identities`, in one statement. What it answers decides what a purge takes, so it is
    a decision read."""
    if not identities:
        return {}
    wanted = {other_name(ident): ident for ident in identities}
    with decision_reads():
        found = await memory_rows_by_identity_keys(
            list(wanted), sequential=True, include_tombstoned=True
        )
    return {wanted[o]: row for o, row in found.items()}


async def _own_ids(
    org: str,
    namespace: str,
    group: list[str],
    ids: Mapping[str, Collection[str]],
    with_ids: Mapping[str, Collection[str]],
    here: Collection[str],
) -> dict[str, set[str]]:
    """Each key's ids (`_held_ids`) with those `with_ids` names for it, less every id held
    at a key outside `group`: one a row of the namespace there holds
    (`store.ids_at_other_keys`), and under Postgres one the authority holds a head of
    there (`head_keys_by_ids`), which ClickHouse may not hold yet. An id a head of the
    group's keys holds (`here`, as the memory authority read them) is purged with them
    whatever another key holds of it, in both storage modes: its rows by id go, and under
    Postgres its delete by (namespace, id) takes its head at every key. Its caller
    (`decision_moves.purge_left`) runs only while the key holds no head but the copy a
    move of the collection's decision made there, whose rows at every other key of the
    mirror the narrowing removes with it (`decision_narrowing._moves_left`)."""
    every = {k: set(ids.get(k, ())) | set(with_ids.get(k, ())) for k in group}
    flat = {i for held in every.values() for i in held}
    elsewhere = await store.ids_at_other_keys(org, namespace, group, flat)
    if pg.enabled() and flat:
        keys = await pg_memory.head_keys_by_ids(org, namespace, sorted(flat))
        elsewhere |= {i for i, at in keys.items() if at - set(group)}
    elsewhere -= set(here)
    return {k: held - elsewhere for k, held in every.items() if held - elsewhere}


async def _held_ids(
    org: str,
    namespace: str,
    identity: store.Identity,
    group: list[str],
    heads: Mapping[IdentityKey, MemoryRow],
    *,
    derived: bool,
    schemas: tuple[str, ...] | None,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Every memory id each key of `group` ever held, its newest row's (`heads`)
    included, and every record id it holds: under the Postgres authority a promoted
    head's id and a record whose send is pending too."""
    ids = await store.incarnations(org, namespace, group, identity=identity)
    for ident, row in heads.items():
        ids.setdefault(store.key_of(ident), set()).add(str(row.memory_id))
    if pg.enabled() and identity == store.SHARED:
        # A promoted row's head has its own id, which no memory row holds.
        for key, head in (await pg_shared.promoted_heads(org, namespace, group)).items():
            ids.setdefault(key, set()).add(head.memory_id)
    records = await store.record_ids(org, namespace, group, identity=identity, derived=derived)
    if pg.enabled():
        # A record whose send is pending is in no ClickHouse table yet.
        pending = await pg_records.record_ids_of(
            org, namespace, group, writer=identity, schemas=schemas
        )
        for key, held in pending.items():
            records.setdefault(key, set()).update(held)
    return ids, records


async def _unmoved(judged: Mapping[IdentityKey, int | None]) -> None:
    """HeadsMoved naming the keys whose head, under the name each identity of `judged`
    names, stands at another version than the one it maps to; a key with no head left
    passes, its rows going already. One row read of the heads under both names, before
    the names' prune, and again inside the fence, which holds the keys' ClickHouse writes
    back, so no such write lands between that read and the deletes; under Postgres the
    transaction that deletes checks them again (`_moved_from`). Nothing is read for a
    caller that judged no head."""
    if not judged:
        return
    with decision_reads():
        heads = await memory_rows_by_identity_keys(
            list(judged), sequential=True, include_tombstoned=True
        )
    _moved_from({i: int(row.version) for i, row in heads.items()}, judged)


def _moved_from(
    versions: Mapping[IdentityKey, int], held: Mapping[IdentityKey, int | None]
) -> None:
    """HeadsMoved naming the keys whose head (`versions`, a key with none absent) stands
    at another version than `held` names for it, or where it names none."""
    moved = {store.key_of(i) for i, v in versions.items() if i in held and v != held[i]}
    if moved:
        raise HeadsMoved(sorted(moved))


async def request_stamp(org: str, namespace: str) -> int | None:
    """A version at or below which no change request of `namespace` is still on its way,
    for a decision move to draw before its copy (`purge_keys`'s `asks_since`), and for a
    carry of the requests its purge found missing to draw before its own, so a copy bounded
    by it reads every request written at or below it, and none above. A request draws its
    version once its write holds its place (`change_requests.put`'s `admit`). Under
    ClickHouse alone that place is a stripe of the namespace's scope, and the stamp is drawn
    inside the forget fence of the namespace at user id '-', which takes every stripe. Under
    Postgres it is a content delivery row committed before the version, and the stamp is
    drawn before the namespace's rows are read and waited out (`_content_sends_left`). None
    when the fence is busy, an erasure holds the org, or a send is left at the wait's end."""
    drawn: list[int] = []

    async def draw(_: Uncertain) -> None:
        stamp = next_version()
        if not pg.enabled() or not await _content_sends_left(org, namespace):
            drawn.append(stamp)

    rows = [{"org": org, "namespace": namespace, "user_id": "-"}]
    if not await _fenced(org, namespace, rows, draw, waiting="the move"):
        return None
    return drawn[0] if drawn else None


async def _asks_held(
    org: str,
    namespace: str,
    held_in: str,
    ids: Mapping[str, Collection[str]],
    *,
    since: Mapping[str, int],
    of: Mapping[str, Collection[str]] | None = None,
) -> None:
    """AsksLeft naming each key whose `ids`, or the ids `of` names for it in their place (a
    key `of` leaves out counts its own), hold a change request in `namespace`, written at a
    version newer than the key's stamp in `since` (0 for one it leaves out; an id two keys
    hold counts from the lower), that `held_in` holds at no version as new
    (`change_requests.not_held_in`). One written before the stamp was there for the copy or
    carry that drew it, and `held_in` lacks it only where a write there deleted it since.
    Read last before the ClickHouse deletes, which take a key's requests by memory id: under
    ClickHouse alone inside the fence that holds a request's write back, and under Postgres,
    where a request is a content send that takes no fence, once the wait for the namespace's
    content sends found none left; a group that finds one left runs neither and answers
    unconfirmed, for the next call to wait again."""
    if of is not None:
        ids = {k: set(of.get(k, held)) for k, held in ids.items()}
    every: dict[str, int] = {}
    for key, held in ids.items():
        stamp = since.get(key, 0)
        for i in held:
            every[i] = min(every.get(i, stamp), stamp)
    left = await change_requests.not_held_in(org, namespace, held_in, every.keys(), since=every)
    if lacking := {k: held for k, held in ids.items() if set(held) & left}:
        raise AsksLeft(lacking)


async def _downgrade_and_announce(
    org: str, namespace: str, group: Sequence[str], heads: Iterable[MemoryRow]
) -> None:
    """Once the group's rows are deleted: the summaries consolidated from each key
    downgraded, and a `memory.tombstoned` event for each head that was live."""
    live = [row for row in heads if row.tombstoned_at is None]
    for key in group:
        try:
            await downgrade_consolidated_dependents(org, namespace, key)
        except Exception as e:  # noqa: BLE001 — a summary's downgrade must not keep the purge back
            log.warning("decision purge: summaries of a purged key kept: %s", type(e).__name__)
    if live:
        await webhooks.announce(
            [("memory.tombstoned", memory_change(r, int(r.version))) for r in live]
        )


async def _focus_resting(org: str, namespace: str, keys: list[str]) -> None:
    """Queue the pages resting on the confirmed keys for the settle: no version is left
    for a delta read to find them by."""
    from server.knowledge.app import resting_documents

    try:
        n = await resting_documents.focus_resting(org, namespace, keys)
    except Exception as e:  # noqa: BLE001 — the purge is confirmed; the rolling sweep settles the pages within a day
        log.warning("decision purge: resting pages not queued: %s", type(e).__name__)
        return
    if n:
        log.info("decision purge: %d resting pages queued", n)


async def _record_heads_and_sends(
    org: str,
    namespace: str,
    identity: store.Identity,
    group: list[str],
    records: dict[str, set[str]],
    *,
    schemas: tuple[str, ...] | None,
    only_read: bool = False,
) -> list[content_deliveries.InFlight]:
    """Step 3 of a group under the Postgres authority, inside its fence, once the
    authority's rows of the group's ids are deleted: its writer's record heads go, nothing
    sent to ClickHouse yet, and `records` takes each record id a head committed since the
    reads names. `only_read`: only the heads of the records read go
    (`pg_records.purge_writer_heads`). The namespace's content sends left at the end of the
    wait for them (`_content_sends_left`)."""
    every = {r for held in records.values() for r in held}
    gone = await pg_records.purge_writer_heads(
        org, namespace, group, every, writer=identity, schemas=schemas, only_read=only_read
    )
    # A head a write committed since the reads names a record they missed.
    for key, held in gone.items():
        records.setdefault(key, set()).update(held)
    return await _content_sends_left(org, namespace)


async def _content_sends_left(org: str, namespace: str) -> list[content_deliveries.InFlight]:
    """Wait for the namespace's content sends in flight, up to `SENDS_SHARE` of the fence
    block's time left, and answer those still there. Read after the Postgres deletes
    committed: a send admitted under a purged key's head lock before them opened its row
    before that. A chunk send takes no head lock: one that opens later retires its own
    chunks once its read after the insert finds the key gone (`set_chunks`)."""
    end = rmt_carry.lease_writes_end()
    if end is None:
        raise RuntimeError("the purge waits for content sends inside its fence")
    now = time.monotonic()
    until = now + (end - rmt_carry.send_bound_s() - now) * SENDS_SHARE
    seen = await content_deliveries.in_scope(org, [namespace])
    return await content_deliveries.wait_gone(org, seen, until=until)


def _rows(org: str, namespace: str, rows: Iterable[KeyInNamespace]) -> list[dict[str, str]]:
    """The rows as the forget fence and the Postgres deletes take them."""
    return [dict(zip(IDENTITY_COLUMNS, (org, namespace, *row), strict=True)) for row in rows]


async def _fenced(
    org: str,
    namespace: str,
    rows: list[dict[str, str]],
    step: Callable[[Uncertain], Awaitable[None]],
    *,
    waiting: str,
) -> bool:
    """Run `step` inside the rule-256 fence a forget takes over `rows`
    (`refusals.forget_fence`), passing it the block's mark of uncertain sends. False when
    the fence was busy or an erasure holds the org, logged: `waiting` waits for the next
    call."""
    fence = refusals.forget_fence(rows)
    try:
        async with lease_writes.fenced_many(
            sorted(fence.names), gates=fence.gates, slots=fence.slots, wait_s=write_limit_s()
        ) as uncertain:
            await step(uncertain)
    except lease_writes.FenceUnavailableError as e:
        log.warning(
            "decision purge fence unavailable",
            extra={"org": org, "namespace": namespace, "cause": lease_writes.cause_summary(e)},
        )
        return False
    except refusals.RefusalLocked:
        log.info("decision purge: an erasure holds %s; %s waits for the next call", org, waiting)
        return False
    return True


async def _send_mutations(
    org: str, namespace: str, rows: Mapping[KeyInNamespace, Collection[str]]
) -> None:
    """The mutations of a derived call's rows its groups deleted and left unconfirmed, each
    with every id it held: once for the call, one statement a table for every writer,
    inside one forget fence over the rows (`store.send_mutations`). A table takes no
    mutation while one runs, so a mutation a group sent would keep each later group's
    rows waiting a pass. A busy fence, an erasure holding the org or a failure leaves them
    to the next pass, which finds the rows again by their history."""
    if not rows:
        return

    async def send(uncertain: Uncertain) -> None:
        uncertain(True)
        with governance_journal.not_journalled("decision.purge"):
            await store.send_mutations(org, namespace, rows)
        uncertain(False)

    try:
        await _fenced(org, namespace, _rows(org, namespace, rows), send, waiting="the mutations")
    except Exception as e:  # noqa: BLE001 — the rows confirmed must still be answered
        log.warning("decision purge: derived rows' mutations not sent: %s", type(e).__name__)
        pass_context.note_failure(e, "purge_derived")


def _ids_of(part: Sequence[str], ids: Mapping[str, Collection[str]]) -> dict[str, Collection[str]]:
    return {k: ids[k] for k in part if k in ids}


async def _delete(
    org: str,
    namespace: str,
    identity: store.Identity,
    parts: Sequence[list[str]],
    ids: Mapping[str, Collection[str]],
    records: Mapping[str, Collection[str]],
    shared: set[str],
    *,
    vectors: Literal["now", "window"],
    due_by: datetime | None,
    derived: bool,
    kept: Collection[KeyInNamespace],
    side_kept: Collection[KeyInNamespace],
    only_read: bool = False,
) -> None:
    """Step 4 inside the fence, a part of the group at a time: every copy a lightweight
    delete takes, the heads last, with `derived` the tables only a derived row fills
    (`store.delete_derived`: the procedure runs and corrections leave a key a row of
    `side_kept` shares), with `only_read` of the records only those `records` holds. The
    mutations follow (`store.send_mutations`)."""
    for part in parts:
        part_ids = _ids_of(part, ids)
        part_records = sorted({r for k in part for r in records.get(k, ())})
        await store.delete_embeddings(
            org, namespace, part, vectors=vectors, due_by=due_by, identity=identity
        )
        await store.delete_rows(
            org,
            namespace,
            part,
            part_ids,
            part_records,
            identity=identity,
            derived=derived,
            kept=kept,
            only_read=only_read,
        )
        # After the chunks' delete: a purge rebuild that began before it would copy them.
        await store.request_index_purge(
            MEMORY_CHUNK_INDEX, org, namespace, vectors=vectors, due_by=due_by
        )
        unshared = [k for k in part if k not in shared]
        for pair in store.GRAPH_PAIRS:
            owned = await store.graph_owned_only(pair, org, namespace, unshared)
            await store.delete_graph(pair, org, namespace, owned)
        await store.delete_links(org, namespace, unshared)
        # A derived row's cached answers go in the key step, under the namespace's name.
        await store.delete_after_graph(
            org, namespace, part, part_ids, identity=identity, kept=kept, caches=not derived
        )
        if derived:
            await store.delete_derived(
                org, namespace, part, identity=identity, kept=kept, side_kept=side_kept
            )
        # A purged decision's review records go with it (they hold who confirmed it and
        # their reason and note), under every id the key ever held.
        await decision_reviews.delete_by_memory_ids(
            org, namespace, sorted(set().union(*part_ids.values()))
        )
        await store.delete_heads(org, namespace, part, identity=identity)


async def _names_held(
    org: str,
    namespace: str,
    identity: store.Identity,
    parts: Sequence[list[str]],
    ids: Mapping[str, Collection[str]],
) -> set[str]:
    """The names the group's rows hold (`store.names_held`)."""
    names: set[str] = set()
    with decision_reads():
        for part in parts:
            names.update(
                await store.names_held(org, namespace, part, _ids_of(part, ids), identity=identity)
            )
    return names


async def _projections_landed(org: str, namespace: str) -> None:
    """Wait for the namespace's graph projections in flight, at most `STALE_PENDING_S`: a
    projection writes its names after its row."""
    with decision_reads():
        await graph_write_marks.wait_projections(
            org, namespace, wait_s=graph_write_marks.STALE_PENDING_S
        )


async def _prune_names(
    org: str, namespace: str, names: Collection[str], read: Collection[str]
) -> None:
    """The names no other row holds and no person decision names, removed from the alias
    map, its blocking keys, the degree rows and the one-time pass's entries
    (`entity_names.prune_names`). Neither a row of the ids the purge `read` nor a link row
    whose memory row is gone (`store.links_without_rows`) holds one, whatever its writer:
    its mutation is still to run. Under Postgres a row whose publication is pending is in
    no ClickHouse table yet, so a link row of an id with a live head still holds.

    Run before the fence, while the group's rows exist: a row left naming one raises
    before any of them goes, so the next call reads the names again. Run again after the
    deletes, over the names read before and inside the fence. Never inside the fence,
    whose deadline has no room for the mutations it awaits."""
    if not names:
        return
    with decision_reads():
        gone = await store.links_without_rows(org, namespace, names)
        if gone and pg.enabled():
            gone -= (await pg_memory.heads_by_ids(org, namespace, sorted(gone))).keys()
        others, params = store.name_holders({*read, *gone})
        await entity_names.prune_names(
            org, {(namespace, name) for name in names}, others=others, params=params
        )


async def _clean(
    org: str,
    namespace: str,
    identity: store.Identity,
    parts: Sequence[list[str]],
    ids: Mapping[str, Collection[str]],
    identities: Sequence[IdentityKey],
    *,
    schemas: Sequence[str] | None,
    by_id: bool = False,
) -> list[str]:
    """The residue check, a part at a time as the deletes bound them: the keys with
    nothing left, with `by_id` in the tables a delete by id takes too
    (`store.residue`). Under Postgres a memory, shared or record head the authority still
    holds counts too."""
    left: set[str] = set()
    for part in parts:
        left.update(
            await store.residue(
                org, namespace, part, _ids_of(part, ids), identity=identity, by_id=by_id
            )
        )
    if pg.enabled():
        every = [k for p in parts for k in p]
        heads = await pg_memory.heads_by_keys(identities, include_tombstoned=True)
        left.update(store.key_of(ident) for ident in heads)
        if identity == store.SHARED:
            left.update(await pg_shared.promoted_heads(org, namespace, every))
        left.update(
            await pg_records.writer_head_keys(
                org, namespace, every, writer=identity, schemas=schemas
            )
        )
    return [k for part in parts for k in part if k not in left]


def _by_mark(keys: Sequence[str], kept_there: Mapping[str, str]) -> list[tuple[str, list[str]]]:
    """`keys` split by the `kept_by` their `deleted` edges take, the mark `kept_there`
    maps each to ('' for none), by mark, each part in order and none empty."""
    parts: dict[str, list[str]] = defaultdict(list)
    for k in keys:
        parts[kept_there.get(k, "")].append(k)
    return sorted(parts.items())


async def _confirm(
    org: str,
    clean: list[MemoryKey],
    *,
    cause: str,
    pass_id: str,
    kept_by: str = "",
    left_there: bool = False,
) -> list[str]:
    """The edges of the keys with nothing left (`_clean`) written `deleted`, each with the
    label its key's edges record of its decision (`_record_labels`) and `kept_by`, why a
    person or a process stands behind the row the purge left under the key's other name
    ('' for none): no edge reads `deleted` while a row of its key is readable under the
    name the purge took. An erasure deletes every edge of its keys instead, unless
    `left_there`: the purge left the rows under the keys' other name (a keep's, and a
    decision move's, whose cause no erasure branch reads), which the lineage worker's
    residue pass finds by their `deleted` edges alone (`decision_residue`). With a restore
    in `kept_by`, the `kept` edges, which record it, go in a write of their own once every
    other edge is written: a move's write leaves no mark where the key's address-less row
    holds a deletion the counts take (`decision_sources.set_edge_state`), so a confirm cut
    short keeps the restore on the edges that record it for the next call. Answers the
    keys confirmed."""
    edges = await decision_sources.edges_of_decisions(org, clean)
    erasure = cause == ERASURE_CAUSE and not left_there
    todo = [e for es in edges.values() for e in es if erasure or e.state != "deleted"]
    last = [kept_by == RESTORED and e.state == "kept" for e in todo]
    first = [e for e, held in zip(todo, last, strict=True) if not held]
    write = functools.partial(
        decision_sources.set_edge_state,
        state="deleted",
        cause=cause,
        kept_by=kept_by,
        pass_id=pass_id,
        recorded_label=True,
        left_there=left_there,
    )
    written = await write(first) if first else 0
    if written == len(first) < len(todo):
        written += await write([e for e, held in zip(todo, last, strict=True) if held])
    if written == len(todo):
        return [c[4] for c in clean]
    # An edge rewritten since its read keeps its key unconfirmed until the next call.
    again = await decision_sources.edges_of_decisions(org, clean)
    held = {k for k, es in again.items() if any(erasure or e.state != "deleted" for e in es)}
    return [c[4] for c in clean if c not in held]
