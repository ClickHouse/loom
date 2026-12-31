"""Erasure statements of the label state (docs/architecture/labels.md): a shadow's label
sets (`loom.label_sets`, keyed by the shadow `<namespace>~derived`), a target's removal
entries (`loom.label_removals`, keyed by the target) and the items of per-item labels
(`loom.label_item_sets`, keyed by the item's mirror).

A namespace's rows go with it: the namespace scope names each target's shadow too
(`saga_steps.erased_scope`), so a target's label sets go with it, and a mirror's items go
with the mirror, so every label set that carried one loads short and reads for nobody. So
do its label settings (`loom.namespace_label_settings`, no content), so a later owner of
the name inherits none; its incarnation (`loom.namespace_incarnations`) outlives it. A
user's label sets are those that hold a person entry of the user under any of the user's
spellings (`saga_steps.folded_spellings`); a removal entry names a namespace, never a
person, and an item set names items, so the user scope holds neither. A person entry is
plain (`user:<subject>`), in a bot's form (`user:<subject>/<bot>`), the form a bot's write
made for that one person carries, or kept (`user:<subject>#kept`). The kept form of a
subject spelled like a writer identity (`bot:<family>`, `tok:<jti>`, `ses:<sid>`) is that
writer identity's entry, never a person's (`label_scope.is_writer_entry`), so a user
erasure leaves it. The user predicate is the census's too
(`server/erasure/store/census.py`), so the two never drift.

An erasure of a label namespace reaches the rows of other namespaces labelled with it or
carrying a removal entry naming it (`labels.label_reached_rows`): `erase_reached` deletes
those its plan admits from every table that carries the label columns but the document
tables, whose rows go with their documents (`reached_documents`), and `count_outside`
counts the rest. A key whose latest version it takes goes whole, every version in its
head, history and dependent tables, and so does a skill, whose reads fold every act
(`FAMILIES`), so no older version is served again. A thread keeps its row and loses its
title (`_untitle_threads`). A document whose latest version it takes goes whole through
the document steps; one whose latest version stays loses its taken versions alone: their
chunks and postings (`delete_version_chunks`), their vector copies (`version_copies`), the
rows of the revisions only they hold (`taken_revisions`), and last their rows of
`loom.documents` (`delete_version_documents`), with the originals only they name
(`taken_originals`). In a derived shadow the turns a capture stored apart there, which
carry no label column, go before the rows that name them (`reached_turns`): those the
links of a memory key it takes whole, or a raw-turn chunk it reaches, name, and no memory
it leaves links. After its documents then go, each with its open row and every
version, the episodes with a reached version the plan admits whose label no version left at
their address carries (`reached_episodes`, `delete_episodes`), and at a release, before the
taken versions go and again after, those of a taken version's label that no other version
carries (`labelled_episodes`).

A publication request (`loom.publication_requests`) names the shadow of the row it asks
about, its person and the people it asks: it goes with the shadow's namespace, and with any
of the people it names, through the same steps. The record of a shadow's label sets whose
items left Loom (`loom.label_items_gone`) holds ids alone and goes with the shadow's
namespace.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any, Final, NamedTuple

from server.core import label_scope, pg
from server.core.ch import sequential_reads
from server.core.ch_params import chunks, chunks_multi, rendered_width
from server.core.ch_writes import committed_insert_settings
from server.core.datetimes import naive_utc_now_seconds
from server.core.naming import target_of
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.erasure.store.mutations import DOC_FILTER_KINDS, delete_scoped
from server.erasure.store.predicates import MIRROR_NS_EQ, NS_EQ
from server.erasure.store.steps_held import vector_rows_sql
from server.knowledge.domain.chunk_terms import CHUNK_ROWS, TERM_ROWS
from server.knowledge.domain.item_links import ENDS_TABLE
from server.knowledge.domain.marks import EpisodeKey
from server.knowledge.domain.vector_copy import CopyRows

LABEL_SETS: Final = "loom.label_sets"
LABEL_REMOVALS: Final = "loom.label_removals"
LABEL_ITEM_SETS: Final = "loom.label_item_sets"
LABEL_SETTINGS: Final = "loom.namespace_label_settings"
PUBLICATION_REQUESTS: Final = "loom.publication_requests"
LABEL_ITEMS_GONE: Final = "loom.label_items_gone"
# A publication request naming one of the user's lower-cased spellings as a holder, or as
# its person: one statement per column, each through its own index (`holders_bloom`, the
# org's rows for the requester), since a skip index prunes no OR across columns.
REQUEST_HOLDER: Final = "hasAny(holders, {spellings:Array(String)})"
REQUEST_REQUESTER: Final = "requester IN {spellings:Array(String)}"
REQUEST_USER_BRANCHES: Final = (REQUEST_HOLDER, REQUEST_REQUESTER)
REQUEST_USER: Final = f"({REQUEST_HOLDER} OR {REQUEST_REQUESTER})"
# A label set that holds a person entry, plain, kept or in a bot's form, whose person
# (`label_scope.person_of`: `<P>` of `user:<P>`, `user:<P>#kept` and `user:<P>/<bot>`,
# lower-cased, without the `#0` an older build's write appends) is one of the user's
# lower-cased spellings; a kept entry whose person is spelled like a writer identity is
# that writer identity's, never a person's.
LABEL_SET_USER: Final = (
    "arrayExists(e -> startsWith(lowerUTF8(e), 'user:') AND has({spellings:Array(String)},"
    " splitByChar('/', replaceRegexpOne(substring(lowerUTF8(e), 6), '#(0|kept)$', ''))[1])"
    " AND NOT (endsWith(lowerUTF8(e), '#kept')"
    f" AND match(substring(lowerUTF8(e), 6), '{label_scope.WRITER_IDENTITY_PATTERN}')),"
    " input_namespaces)"
)


async def delete_label_state_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """The namespaces' removal entries, their label sets, the publication requests of
    their shadows' rows and the record of their shadows' sets whose items left, then the
    items of their mirrors. The rows deleted."""
    n = 0
    for table, where in (
        (LABEL_REMOVALS, NS_EQ),
        (LABEL_SETS, NS_EQ),
        (PUBLICATION_REQUESTS, NS_EQ),
        (LABEL_ITEMS_GONE, NS_EQ),
        (LABEL_ITEM_SETS, MIRROR_NS_EQ),
    ):
        n += await delete_scoped(table, org=org, scope_where=where, params={"ns": namespace}, ch=ch)
    return n


async def delete_label_sets_by_user(
    org: str, spellings: Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """The label sets that hold a person entry of any of `spellings` (the user's), in every
    shadow of the org, then the publication requests naming any of them. The rows
    deleted."""
    params = {"spellings": sorted({s.lower() for s in spellings})}
    n = await delete_scoped(LABEL_SETS, org=org, scope_where=LABEL_SET_USER, params=params, ch=ch)
    for where in REQUEST_USER_BRANCHES:
        n += await delete_scoped(
            PUBLICATION_REQUESTS, org=org, scope_where=where, params=params, ch=ch
        )
    return n


async def delete_label_settings_by_namespace(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """The namespaces' label settings. The rows deleted."""
    if not namespaces:
        return 0
    return await delete_scoped(
        LABEL_SETTINGS, org=org, scope_where=NS_EQ, params={"ns": list(namespaces)}, ch=ch
    )


# Every table whose rows carry the label columns, but the document tables: a reached
# document goes with its chunks, vectors, terms and original through the document steps.
REACH_TABLES: Final = tuple(
    sorted(
        {
            *label_scope.LABELLED_TABLES,
            *label_scope.DEPENDENT_TABLES,
            *label_scope.CARRYING_DERIVED,
            *label_scope.LABELLED_HISTORY,
        }
        - set(DOC_FILTER_KINDS)
    )
)
DOCUMENTS: Final = "loom.documents"
THREADS: Final = "loom.conversation_threads"
EPISODES: Final = "loom.document_marks"
OPEN_MARKS: Final = "loom.document_open_marks"
# The head and derived tables `count_outside` counts: the link ends are the links again,
# by end, written by their view, so each link is counted once, in `item_links`.
_OUTSIDE_TABLES: Final = tuple(
    sorted({*label_scope.LABELLED_TABLES, *label_scope.CARRYING_DERIVED} - {ENDS_TABLE})
)
_REACHED: Final = (
    "(label_set_id IN {reach_sets:Array(UInt64)}"
    " OR hasAny(reach_removed, {reach_entries:Array(String)}))"
)
_ADMITTED: Final = "label_set_id IN {admitted:Array(UInt64)}"
# (address, version) pairs of documents.
_PAIRS: Final = "{pairs:Array(Tuple(String, UInt64))}"


class _Family(NamedTuple):
    """The tables that hold the versions of one kind of row, by the key that names a row's
    versions: each column a String term. `versions`: the tables whose versions decide, each
    with the column that orders them, the head first, then its history. `dependents`:
    tables whose rows copy a version's label columns, each with the columns that name the
    key there. `fold`: a key reads as the fold of all its rows (a skill's acts), not as its
    latest version."""

    key: tuple[str, ...]
    versions: tuple[tuple[str, str], ...]
    dependents: tuple[tuple[str, tuple[str, ...]], ...] = ()
    fold: bool = False

    def deletes(self) -> list[tuple[str, tuple[str, ...]]]:
        """Each table with its key columns, in the order its deletes run: the head last,
        so a run stopped part way reads the keys from it again."""
        return [*self.dependents, *((t, self.key) for t, _ in reversed(self.versions))]


_MEMORY_KEY: Final = ("agent", "user_id", "session_id", "memory_key")
# A record id names one record, whatever memory key it holds.
_RECORD_KEY: Final = ("schema_name", "toString(record_id)")
# A key whose latest version is a hit goes whole, every version of it in each table of its
# family: deleting the reached versions alone would serve an older one again. A fold's key
# goes whole once it holds a hit and no reached row the plan leaves. A reached row the plan
# leaves keeps the skill hidden from every reader. A table of `REACH_TABLES` in no family
# (`APPENDED`) holds rows that replace none, so each reached row goes alone; `THREADS`,
# whose rows carry removals for their titles alone, is neither (`_untitle_threads`). The
# Postgres step takes a memory head with every revision or leaves it whole, its revisions
# in the journal until the journal's horizon drops them, while the reached versions of a
# key whose head stays go here. Either way each reached version is read by no one once the
# erasure moves the name's incarnation, and `count_outside` counts a reached head left.
FAMILIES: Final = (
    _Family(
        _MEMORY_KEY,
        (("loom.memory", "version"), ("loom.memory_versions", "version")),
        (
            ("loom.memory_embeddings", _MEMORY_KEY),
            ("loom.memory_chunks", ("agent", "user_id", "session_id", "parent_memory_key")),
        ),
    ),
    _Family(
        _RECORD_KEY,
        (("loom.memory_records", "version"), ("loom.memory_record_versions", "version")),
        (("loom.memory_record_fields", _RECORD_KEY),),
    ),
    _Family(
        ("brief_key",),
        (("loom.session_briefs", "version"), ("loom.session_brief_revisions", "version")),
    ),
    _Family(("report_id",), (("loom.knowledge_reports", "version"),)),
    _Family(
        ("agent", "user_id", "session_id", "run_id", "block_key"),
        (("loom.working_memory", "version"),),
    ),
    _Family(("embedding_model", "thread_id", "msg_id"), (("loom.conversation_embeddings", "ts"),)),
    _Family(
        ("agent", "user_id", "entity", "embedding_model"), (("loom.entity_summaries", "version"),)
    ),
    _Family(("toString(level)", "entity"), (("loom.entity_communities", "version"),)),
    # A read hides a skill whole while one of its acts is hidden.
    _Family(("name",), (("loom.skills", "seq"),), fold=True),
)
APPENDED: Final = tuple(
    sorted(
        set(REACH_TABLES)
        - {t for f in FAMILIES for t, _ in (*f.versions, *f.dependents)}
        - {THREADS}
    )
)


def _hit(admitted: Sequence[int] | None) -> str:
    """A reached row the plan admits (`admitted` None: every reached row)."""
    return _REACHED if admitted is None else f"{_REACHED} AND {_ADMITTED}"


def _reach_params(
    namespace: str, sets: Sequence[int], entries: Sequence[str], admitted: Sequence[int] | None
) -> dict[str, Any]:
    """The parameters `NS_EQ` and `_hit(admitted)` bind."""
    params: dict[str, Any] = {
        "ns": namespace,
        "reach_sets": list(sets),
        "reach_entries": list(entries),
    }
    if admitted is not None:
        params["admitted"] = list(admitted)
    return params


def reached_where(
    namespace: str, sets: Sequence[int], entries: Sequence[str], admitted: Sequence[int] | None
) -> tuple[str, dict[str, Any]]:
    """The namespace's reached rows the plan admits (`admitted` None: every one), with its
    parameters."""
    return f"{NS_EQ} AND {_hit(admitted)}", _reach_params(namespace, sets, entries, admitted)


async def erase_reached(
    org: str,
    namespace: str,
    sets: Sequence[int],
    entries: Sequence[str],
    admitted: Sequence[int] | None,
    *,
    ch: _CHClient | None = None,
) -> int:
    """The namespace's reached rows the plan admits (`reached_where`) out of every table of
    `REACH_TABLES`, each version, every version of a key whose latest version is one
    (`FAMILIES`), and a thread's title in place of its row (`_untitle_threads`). The rows
    deleted."""
    client = ch or _default_client()
    where, params = reached_where(namespace, sets, entries, admitted)
    n = 0
    for table in APPENDED:
        n += await delete_scoped(table, org=org, scope_where=where, params=params, ch=client)
    hit = _hit(admitted)
    for family in FAMILIES:
        keys = await _whole_keys(client, org, family, hit, params)
        for table, key in family.deletes():
            n += await _delete_keys(client, org, table, key, keys, hit, params)
    return n + await _untitle_threads(client, org, where, params)


async def count_reached(
    org: str,
    namespace: str,
    sets: Sequence[int],
    entries: Sequence[str],
    admitted: Sequence[int] | None,
    *,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """The namespace's reached rows the plan admits (`reached_where`) stored in each table
    of `REACH_TABLES`, every row counted as `erase_reached` deletes it, a tombstone too:
    none once the step ran, but a row stored after its read. One statement, read
    sequentially consistent; a table that holds none is left out."""
    where, params = reached_where(namespace, sets, entries, admitted)
    counts = " UNION ALL ".join(
        f"SELECT '{table}' AS t, count() AS n FROM {table} WHERE org = {{org:String}} AND {where}"
        for table in REACH_TABLES
    )
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(counts, {"org": org, **params})
    return {str(r["t"]): int(r["n"]) for r in rows if int(r["n"])}


def _key_versions(where: str, hit: str) -> str:
    """The memory versions of the keys `where` names, in the head table and its history,
    each with whether it is a hit (`hit`), as `h`."""
    return " UNION ALL ".join(
        "SELECT namespace, agent, user_id, session_id, memory_key, memory_id, version, "
        f"({hit}) AS h FROM {table} WHERE org = {{org:String}} AND {where}"
        for table in ("loom.memory", "loom.memory_versions")
    )


# The turns of the namespace a raw-turn chunk that is a hit copies, by the chunk's links
# (`loom.memory_chunk_sources`), each with its session and the chunk's user.
_CHUNK_TURNS: Final = """
    SELECT assumeNotNull(s.evidence_id) AS evidence_id, s.session_id AS session_id,
        c.user_id AS user_id
    FROM (
        SELECT session_id, chunk_index, content_sha256, evidence_id
        FROM loom.memory_chunk_sources
        WHERE org = {{org:String}} AND {ns} AND isNotNull(evidence_id)
          AND (session_id, chunk_index) IN (SELECT session_id, chunk_index FROM ({chunks}))
    ) AS s
    INNER JOIN ({chunks}) AS c USING (session_id, chunk_index, content_sha256)
"""


def _named_turns(hit: str) -> str:
    """The turns a derived shadow's rows that are hits (`hit`) name, each with the session
    and user of the row that names it: the turns the links of each memory key whose newest
    version is a hit name (`erase_reached` takes it whole), by every memory id its versions
    hold, and the turns a raw-turn chunk that is a hit copies (`_CHUNK_TURNS`)."""
    at = f"org = {{org:String}} AND {NS_EQ} AND ({hit})"
    keys = f"SELECT agent, user_id, session_id, memory_key FROM loom.memory WHERE {at}"
    versions = _key_versions(
        f"{NS_EQ} AND (agent, user_id, session_id, memory_key) IN ({keys})", hit
    )
    chunks = (
        "SELECT DISTINCT session_id, chunk_index, content_sha256, user_id"
        f" FROM loom.memory_chunks WHERE {at}"
    )
    return f"""
        SELECT DISTINCT toString(evidence_id) AS eid, session_id, user_id FROM (
            SELECT l.evidence_id AS evidence_id, g.session_id AS session_id, g.user_id AS user_id
            FROM (
                SELECT memory_key, memory_id, evidence_id FROM loom.memory_belief_sources
                WHERE org = {{org:String}} AND {NS_EQ}
                  AND memory_key IN (SELECT memory_key FROM ({keys}))
            ) AS l
            INNER JOIN (
                SELECT memory_key, arrayJoin(groupUniqArray(memory_id)) AS memory_id,
                    user_id, session_id
                FROM ({versions})
                GROUP BY agent, user_id, session_id, memory_key
                HAVING argMax(h, version)
            ) AS g USING (memory_key, memory_id)
            UNION ALL
            {_CHUNK_TURNS.format(ns=NS_EQ, chunks=chunks)}
        )
    """


# The links of the namespaces `{spaces}` (a shadow and its target) that name one of the
# turns `{eids}`.
_TURN_LINKS: Final = (
    "SELECT namespace, memory_key, memory_id, evidence_id FROM loom.memory_belief_sources"
    " WHERE org = {org:String} AND namespace IN {spaces:Array(String)}"
    " AND evidence_id IN {eids:Array(UUID)}"
)


def _kept_turns(hit: str) -> str:
    """Of the turns `{eids}`, those a memory a step over the shadow `{ns}` leaves links: a
    link of the shadow or its target (`_TURN_LINKS`) whose memory has a version there and
    whose key's newest version is not a hit (`hit`) of the shadow, which a row of the
    target never is."""
    linked = f"(namespace, memory_key) IN (SELECT namespace, memory_key FROM ({_TURN_LINKS}))"
    versions = _key_versions(
        f"namespace IN {{spaces:Array(String)}} AND {linked}", f"{NS_EQ} AND ({hit})"
    )
    return f"""
        SELECT DISTINCT toString(l.evidence_id) AS eid
        FROM ({_TURN_LINKS}) AS l
        INNER JOIN (
            SELECT namespace, memory_key, arrayJoin(groupUniqArray(memory_id)) AS memory_id
            FROM ({versions})
            GROUP BY namespace, agent, user_id, session_id, memory_key
            HAVING NOT argMax(h, version)
        ) AS s USING (namespace, memory_key, memory_id)
    """


async def reached_turns(
    org: str,
    namespace: str,
    sets: Sequence[int],
    entries: Sequence[str],
    admitted: Sequence[int] | None,
    *,
    ch: _CHClient | None = None,
) -> dict[str, set[tuple[str, str]]]:
    """In the derived shadow `namespace`, the turns a capture stored apart that the step
    takes (`loom.memory_evidence` carries no label column), by evidence id, each with the
    (session, user) of every row that names it: the turns the links of a memory key it
    takes whole name, and those a raw-turn chunk it reaches copies, the plan admitting each
    (`_named_turns`), less those a memory the step leaves links, in the shadow or in its
    target (`_kept_turns`): a key of another label, or whose newest version stays, or an
    unlabelled memory of the target. Read before the step takes the rows that name them, so
    a rerun finds them again. Sequentially consistent: a turn this read misses stays."""
    client = ch or _default_client()
    hit = _hit(admitted)
    params: dict[str, Any] = {"org": org, **_reach_params(namespace, sets, entries, admitted)}
    named: dict[str, set[tuple[str, str]]] = {}
    with sequential_reads():
        for r in await client.query_all(_named_turns(hit), params):
            named.setdefault(str(r["eid"]), set()).add((str(r["session_id"]), str(r["user_id"])))
        if named:
            spaces = [namespace, target_of(namespace)]
            kept = await query_all_sliced(
                client,
                _kept_turns(hit),
                {**params, "spaces": spaces, "eids": sorted(named)},
                "eids",
            )
            for r in kept:
                named.pop(str(r["eid"]), None)
    return named


# The columns of a thread's newest version its blank version keeps: all but the title
# and the label columns, which it empties.
_KEPT_THREAD_COLUMNS: Final = (
    "org, namespace, agent, thread_id, metadata, run_id, user_id, created_at, updated_at, "
    "tombstoned_at"
)
THREADS_PAGE: Final = 1_000  # not a setting: threads one read answers and one insert writes


async def _untitle_threads(ch: _CHClient, org: str, where: str, params: dict[str, Any]) -> int:
    """The reached versions of the namespace's threads (`where`) deleted, each thread's row
    kept: its title is the one text it derives from its turns, while its metadata and run
    are the thread's own. So a thread whose newest version is reached first gets a newer
    one with no title, set id or removals, which the delete passes over, `THREADS_PAGE`
    threads at a time by thread id, and the titler titles it again if it has a turn in the
    titler's window and enough turns left; under the Postgres authority the heads'
    blanking publishes that version (`steps_pg.delete_pg_reached`). The newest versions
    are read sequentially consistent, as the delete reaches every replica's. The versions
    deleted."""
    if not pg.enabled():
        page = (
            f"SELECT {_KEPT_THREAD_COLUMNS} FROM {THREADS} FINAL "
            f"WHERE org = {{org:String}} AND {where} AND thread_id > {{after:String}} "
            "ORDER BY thread_id LIMIT {limit:UInt32}"
        )
        after = ""
        while True:
            with sequential_reads():
                newest = await ch.query_all(
                    page, {"org": org, **params, "after": after, "limit": THREADS_PAGE}
                )
            if newest:
                now = naive_utc_now_seconds()
                blanked = [
                    {
                        **r,
                        "title": "",
                        "label_set_id": 0,
                        "reach_removed": [],
                        "updated_at": max(now, r["updated_at"] + timedelta(seconds=1)),
                    }
                    for r in newest
                ]
                await ch.insert(THREADS, blanked, settings=committed_insert_settings())
            if len(newest) < THREADS_PAGE:
                break
            after = str(newest[-1]["thread_id"])
    return await delete_scoped(THREADS, org=org, scope_where=where, params=params, ch=ch)


async def _whole_keys(
    ch: _CHClient, org: str, family: _Family, hit: str, params: dict[str, Any]
) -> list[tuple[str, ...]]:
    """The keys of `family` in the namespace that a `hit` changes and that hold a row that
    is not one, which the hit alone would leave: whose latest version is a hit, or for a
    fold, that hold a hit and no reached row the plan leaves. Read sequentially consistent:
    a newest version another replica holds decides whether the key goes whole."""
    key = f"tuple({', '.join(family.key)})"
    at = f"org = {{org:String}} AND {NS_EQ}"
    reached = f", {_REACHED} AS reached" if family.fold else ""
    versions = " UNION ALL ".join(
        f"SELECT {key} AS k, {order} AS v, ({hit}) AS hit{reached} FROM {table} WHERE {at}"
        for table, order in family.versions
    )
    changes = "min(hit OR NOT reached)" if family.fold else "argMax(hit, v)"
    with sequential_reads():
        rows = await ch.query_all(
            f"SELECT k FROM ({versions}) "
            f"WHERE k IN (SELECT {key} FROM {family.versions[0][0]} WHERE {at} AND {hit}) "
            f"GROUP BY k HAVING {changes} AND NOT min(hit)",
            {"org": org, **params},
        )
    return [tuple(r["k"]) for r in rows]


async def _delete_keys(
    ch: _CHClient,
    org: str,
    table: str,
    key: tuple[str, ...],
    keys: Sequence[tuple[str, ...]],
    hit: str,
    params: dict[str, Any],
) -> int:
    """The namespace's `hit` rows of `table`, and every row of `keys` there (`key`, its
    columns), a chunk of keys a statement. The rows deleted."""
    if not keys:
        where = f"{NS_EQ} AND {hit}"
        return await delete_scoped(table, org=org, scope_where=where, params=params, ch=ch)
    types = ", ".join(["String"] * len(key))
    whole = f"{NS_EQ} AND (({hit}) OR tuple({', '.join(key)}) IN {{keys:Array(Tuple({types}))}})"
    n = 0
    for part in chunks(keys):
        n += await delete_scoped(
            table, org=org, scope_where=whole, params={**params, "keys": part}, ch=ch
        )
    return n


def _documents_with(term: str) -> str:
    """The namespace's rows of `loom.documents` of each document with a row in `term`."""
    at = f"org = {{org:String}} AND {NS_EQ}"
    return f"{at} AND source_uri IN (SELECT source_uri FROM {DOCUMENTS} WHERE {at} AND {term})"


class ReachedDocument(NamedTuple):
    """A document of the namespace with a stored version the plan admits. `whole`: its
    latest version is one, so the document steps take it, which take every version, and
    `versions` holds each stored version; otherwise `versions` holds the admitted ones,
    which go alone, and its latest version stays."""

    uri: str
    whole: bool
    versions: tuple[int, ...]


async def reached_documents(
    org: str,
    namespace: str,
    sets: Sequence[int],
    entries: Sequence[str],
    admitted: Sequence[int] | None,
    *,
    ch: _CHClient | None = None,
) -> list[ReachedDocument]:
    """The namespace's documents with a stored version that is a reached one the plan
    admits (`admitted` None: every reached one), each with the versions the erasure takes
    of it, by address. Read sequentially consistent, as the page's read of the stored
    versions is (`stored_versions`): a version this read missed would read there as
    written again, and stay."""
    hit = _hit(admitted)
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            "SELECT source_uri, argMax(h, version) AS whole, groupUniqArray(version) AS every, "
            "groupUniqArrayIf(version, h) AS hits "
            f"FROM (SELECT source_uri, version, ({hit}) AS h FROM {DOCUMENTS} "
            f"WHERE {_documents_with(hit)}) GROUP BY source_uri ORDER BY source_uri",
            {"org": org, **_reach_params(namespace, sets, entries, admitted)},
        )
    return [
        ReachedDocument(
            str(r["source_uri"]),
            bool(r["whole"]),
            tuple(sorted(int(v) for v in r["every" if r["whole"] else "hits"])),
        )
        for r in rows
    ]


async def stored_versions(
    org: str, namespace: str, uris: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, frozenset[int]]:
    """The stored versions of each of `uris` in the namespace that has one, read
    sequentially consistent: a version written on another replica before the read is in
    it, so a caller that deletes by address leaves that document to the versions it read."""
    client = ch or _default_client()
    out: dict[str, frozenset[int]] = {}
    with sequential_reads():
        for part in chunks(list(uris)):
            rows = await client.query_all(
                f"SELECT source_uri, groupUniqArray(version) AS versions FROM {DOCUMENTS} "
                f"WHERE org = {{org:String}} AND {NS_EQ} "
                "AND source_uri IN {uris:Array(String)} GROUP BY source_uri",
                {"org": org, "ns": namespace, "uris": list(part)},
            )
            out.update({str(r["source_uri"]): frozenset(map(int, r["versions"])) for r in rows})
    return out


def _version_pairs(versions: Mapping[str, Sequence[int]]) -> list[tuple[str, int]]:
    return sorted((uri, int(v)) for uri, vs in versions.items() for v in vs)


async def versions_with_vectors(
    org: str, namespace: str, versions: Mapping[str, Sequence[int]], *, ch: _CHClient | None = None
) -> bool:
    """Whether a chunk of one of the documents' `versions` has a vector copy in a graph
    table, whichever one the namespace's index was placed in, which the document index's
    rebuild drops once its chunks are gone."""
    client = ch or _default_client()
    where = f"org = {{org:String}} AND {NS_EQ} AND (source_uri, doc_version) IN {_PAIRS}"
    for part in chunks(_version_pairs(versions)):
        rows = await client.query_all(
            f"SELECT 1 FROM ({vector_rows_sql('source_uri', where)}) LIMIT 1",
            {"org": org, "ns": namespace, "pairs": list(part)},
        )
        if rows:
            return True
    return False


async def taken_originals(
    org: str, namespace: str, versions: Mapping[str, Sequence[int]], *, ch: _CHClient | None = None
) -> list[str]:
    """The originals the documents' `versions` name, as an original or an extraction
    artifact, that no other stored version of a document of the namespace names: those that
    go with the versions. The other versions are read sequentially consistent, so a version
    written since on another replica keeps its original."""
    client = ch or _default_client()
    taken = set(_version_pairs(versions))
    shas: set[str] = set()
    for pairs in chunks(sorted(taken)):
        rows = await client.query_all(
            "SELECT DISTINCT sha FROM (SELECT arrayJoin([blob_path, artifact_sha256]) AS sha "
            f"FROM {DOCUMENTS} WHERE org = {{org:String}} AND {NS_EQ} "
            f"AND (source_uri, version) IN {_PAIRS}) WHERE sha != ''",
            {"org": org, "ns": namespace, "pairs": list(pairs)},
        )
        shas |= {str(r["sha"]) for r in rows}
    named: set[str] = set()
    with sequential_reads():
        for part in chunks(sorted(shas)):
            rows = await client.query_all(
                "SELECT DISTINCT source_uri, version, sha FROM (SELECT source_uri, version, "
                f"arrayJoin([blob_path, artifact_sha256]) AS sha FROM {DOCUMENTS} "
                f"WHERE org = {{org:String}} AND {NS_EQ} AND (blob_path IN {{shas:Array(String)}} "
                "OR artifact_sha256 IN {shas:Array(String)})) WHERE sha IN {shas:Array(String)}",
                {"org": org, "ns": namespace, "shas": list(part)},
            )
            named |= {
                str(r["sha"])
                for r in rows
                if (str(r["source_uri"]), int(r["version"])) not in taken
            }
    return sorted(shas - named)


async def delete_version_chunks(
    org: str, namespace: str, versions: Mapping[str, Sequence[int]], *, ch: _CHClient | None = None
) -> None:
    """The chunks of the documents' `versions` (address -> versions), each a version of a
    document whose latest version stays, then their postings, term rows first. Their rows
    of `loom.documents`, which a rerun reads the versions from again, go last
    (`delete_version_documents`)."""
    client = ch or _default_client()
    for part in chunks(_version_pairs(versions)):
        pairs = {"ns": namespace, "pairs": list(part)}
        found = await client.query_all(
            "SELECT DISTINCT version_id FROM loom.chunk_terms WHERE org = {org:String} "
            f"AND {NS_EQ} AND {CHUNK_ROWS} AND (source_uri, doc_version) IN {_PAIRS}",
            {"org": org, **pairs},
        )
        await delete_scoped(
            "loom.chunks",
            org=org,
            scope_where=f"{NS_EQ} AND (source_uri, doc_version) IN {_PAIRS}",
            params=pairs,
            ch=client,
        )
        ids = [int(r["version_id"]) for r in found]
        # The term rows first: a chunk row stays until its postings are gone.
        for which in (f" AND {TERM_ROWS}", ""):
            for id_part in chunks(ids):
                await delete_scoped(
                    "loom.chunk_terms",
                    org=org,
                    scope_where=f"{NS_EQ} AND version_id IN {{ids:Array(UInt64)}}{which}",
                    params={"ns": namespace, "ids": list(id_part)},
                    ch=client,
                )


def version_copies(namespace: str, versions: Mapping[str, Sequence[int]]) -> CopyRows:
    """The vector copy rows (`loom.chunk_ivf`) of the documents' `versions` in the
    namespace, the pairs bound a part per parameter: no other namespace's rows, whatever
    their addresses."""
    params: dict[str, Any] = {"erased_ns": namespace}
    terms = []
    for i, part in enumerate(chunks(_version_pairs(versions))):
        params[f"erased_v{i}"] = list(part)
        terms.append(f"(source_uri, doc_version) IN {{erased_v{i}:Array(Tuple(String, UInt64))}}")
    return CopyRows(f"namespace = {{erased_ns:String}} AND ({' OR '.join(terms) or '0'})", params)


async def taken_revisions(
    org: str, namespace: str, versions: Mapping[str, Sequence[int]], *, ch: _CHClient | None = None
) -> dict[str, list[int]]:
    """The revisions of the documents' `versions` that no other stored version of the
    document holds, by address: their text goes with the versions, and so does every row
    the knowledge plane keeps of such a revision. A version that shares its revision with
    one that stays holds that one's text. Read sequentially consistent: a version of the
    revision written since on another replica keeps it."""
    client = ch or _default_client()
    taken: dict[str, set[int]] = {}
    kept: dict[str, set[int]] = {}
    with sequential_reads():
        for part in chunks(sorted(versions)):
            rows = await client.query_all(
                f"SELECT DISTINCT source_uri, revision, version FROM {DOCUMENTS} "
                f"WHERE org = {{org:String}} AND {NS_EQ} AND source_uri IN {{uris:Array(String)}}",
                {"org": org, "ns": namespace, "uris": list(part)},
            )
            for r in rows:
                uri = str(r["source_uri"])
                side = taken if int(r["version"]) in versions[uri] else kept
                side.setdefault(uri, set()).add(int(r["revision"]))
    out = {uri: sorted(revs - kept.get(uri, set())) for uri, revs in sorted(taken.items())}
    return {uri: revs for uri, revs in out.items() if revs}


# A version's label at its address: (source_uri, label_set_id, reach_removed).
_LABELS: Final = "{labels:Array(Tuple(String, UInt64, Array(String)))}"
_EPISODE_KEYS: Final = "(source_uri, cause, mark_id) IN {keys:Array(Tuple(String, String, UUID))}"


async def reached_episodes(
    org: str,
    namespace: str,
    sets: Sequence[int],
    entries: Sequence[str],
    admitted: Sequence[int] | None,
    *,
    ch: _CHClient | None = None,
) -> list[EpisodeKey]:
    """In a derived shadow, read after its documents step: each episode with a reached
    version the plan admits (`admitted` None: every reached one) whose label no row of
    `loom.documents` at its address carries (`_unborne`)."""
    params = _reach_params(namespace, sets, entries, admitted)
    return await _unborne(ch or _default_client(), org, _hit(admitted), params)


async def labelled_episodes(
    org: str,
    namespace: str,
    labels: Sequence[tuple[str, int, Sequence[str]]],
    *,
    leaving: Mapping[str, Sequence[int]],
    ch: _CHClient | None = None,
) -> list[EpisodeKey]:
    """In a derived shadow: each episode with a version of one of `labels` (address, label
    set id, removals) at its address whose label no row of `loom.documents` there carries
    but those of the versions `leaving` names (address -> versions), which the caller takes
    after (`_unborne`). An address's labels and versions are bound in one statement, the
    addresses a slice at a time."""
    client = ch or _default_client()
    at: dict[str, tuple[list[Any], list[tuple[str, int]]]] = {}
    for uri, set_id, removed in sorted((u, s, list(r)) for u, s, r in labels):
        at.setdefault(uri, ([], []))[0].append((uri, set_id, removed))
    for uri, version in _version_pairs(leaving):
        if uri in at:
            at[uri][1].append((uri, version))

    def widths(uri: str) -> tuple[int, int]:
        labelled, pairs = at[uri]
        return sum(map(rendered_width, labelled)), sum(map(rendered_width, pairs))

    out: list[EpisodeKey] = []
    term = f"(source_uri, label_set_id, reach_removed) IN {_LABELS}"
    for part in chunks_multi(sorted(at), widths=widths):
        params = {
            "ns": namespace,
            "labels": [row for uri in part for row in at[uri][0]],
            "pairs": [pair for uri in part for pair in at[uri][1]],
        }
        out += await _unborne(client, org, term, params, kept=_LEFT)
    return out


# The rows of `loom.documents` a subquery reads: none of the versions `pairs` names.
_LEFT: Final = f" AND (source_uri, version) NOT IN {_PAIRS}"


async def _unborne(
    ch: _CHClient, org: str, hit: str, params: dict[str, Any], *, kept: str = ""
) -> list[EpisodeKey]:
    """Each episode of the namespace with a `hit` version whose label (its label set and
    removals) no row of `loom.documents` at its address carries, of the rows `kept` (a term
    of the subquery, `_LEFT` for a release) leaves in: no version that holds it is left (the
    erasure took it, a tombstone or retired-version purge did, or a merge kept a newer one),
    or none once the caller takes the versions `kept` leaves out. Each episode version this
    build writes carries the label of the document version it describes, withheld or
    served, so the version a merge keeps still names it; an older build's carries none.
    `hit` is a term of the label columns alone, so a row the subquery leaves out carries no
    label the term matches. Read sequentially consistent: a version written on another
    replica keeps the episodes of its label."""
    at = f"org = {{org:String}} AND {NS_EQ} AND {hit}"
    with sequential_reads():
        rows = await ch.query_all(
            "SELECT DISTINCT source_uri, cause, toString(mark_id) AS mark "
            f"FROM {EPISODES} WHERE {at} AND (source_uri, label_set_id, reach_removed) "
            f"NOT IN (SELECT source_uri, label_set_id, reach_removed FROM {DOCUMENTS} "
            f"WHERE {at}{kept}) ORDER BY source_uri, cause, mark",
            {"org": org, **params},
        )
    ns = str(params["ns"])
    return [(org, ns, str(r["source_uri"]), str(r["cause"]), str(r["mark"])) for r in rows]


async def delete_episodes(
    org: str, namespace: str, keys: Sequence[EpisodeKey], *, ch: _CHClient | None = None
) -> None:
    """The open row of each episode of `keys`, the namespace's, a tombstoned one too, then
    every version of it, one an older build wrote with no label included. The open row
    holds the episode's section and parts, and one left with no episode would be served as
    the document's open mark, so it goes first: the versions, which a rerun finds the
    episodes by, go last. Each open row goes by its episode's id: at its key the rows of an
    earlier episode end with its tombstone, written below the next episode's first row, so
    none of them is served again."""
    client = ch or _default_client()
    for table in (OPEN_MARKS, EPISODES):
        for part in chunks(sorted(k[2:] for k in keys)):
            await delete_scoped(
                table,
                org=org,
                scope_where=f"{NS_EQ} AND {_EPISODE_KEYS}",
                params={"ns": namespace, "keys": list(part)},
                ch=client,
            )


async def version_labels(
    org: str, namespace: str, versions: Mapping[str, Sequence[int]], *, ch: _CHClient | None = None
) -> list[tuple[str, int, list[str]]]:
    """The labels of the documents' `versions`, each with its address, read before they
    go, sequentially consistent, as `taken_revisions` reads."""
    client = ch or _default_client()
    out: set[tuple[str, int, tuple[str, ...]]] = set()
    with sequential_reads():
        for part in chunks(_version_pairs(versions)):
            rows = await client.query_all(
                "SELECT DISTINCT source_uri, label_set_id, reach_removed "
                f"FROM {DOCUMENTS} WHERE org = {{org:String}} AND {NS_EQ} "
                f"AND (source_uri, version) IN {_PAIRS}",
                {"org": org, "ns": namespace, "pairs": list(part)},
            )
            out |= {
                (str(r["source_uri"]), int(r["label_set_id"]), tuple(r["reach_removed"]))
                for r in rows
            }
    return [(uri, set_id, list(removed)) for uri, set_id, removed in sorted(out)]


async def delete_version_documents(
    org: str, namespace: str, versions: Mapping[str, Sequence[int]], *, ch: _CHClient | None = None
) -> None:
    """The rows of `loom.documents` of the documents' `versions`, after every other row of
    them: a rerun reads the versions from these."""
    client = ch or _default_client()
    for part in chunks(_version_pairs(versions)):
        await delete_scoped(
            DOCUMENTS,
            org=org,
            scope_where=f"{NS_EQ} AND (source_uri, version) IN {_PAIRS}",
            params={"ns": namespace, "pairs": list(part)},
            ch=client,
        )


async def count_outside(
    org: str,
    namespace: str,
    sets: Sequence[int],
    entries: Sequence[str],
    admitted: Sequence[int] | None,
    *,
    waiting: Mapping[str, Sequence[int]] | None = None,
    ch: _CHClient | None = None,
) -> int:
    """The namespace's reached rows of the head and derived tables the step leaves under a
    scoped plan, each version the table's merges keep counted (`_AS_MERGED`), so a rerun
    counts the same rows whatever merged since: each one whose `label_set_id` is not in
    `admitted`, less the versions a held document's wait row names (`waiting`: address ->
    versions), which the release takes. Read after the erase, so a key or document it took
    whole leaves none. Nothing under an `org` plan (`admitted` None), which takes every
    reached row but a held document's, named by its wait row."""
    if admitted is None:
        return 0
    client = ch or _default_client()
    query = {"org": org, **_reach_params(namespace, sets, entries, admitted)}
    outside = f"org = {{org:String}} AND {NS_EQ} AND {_REACHED} AND NOT {_ADMITTED}"
    n = 0
    for table in _OUTSIDE_TABLES:
        n += await _count(client, f"SELECT count() AS n FROM {table} WHERE {outside}", query)
    for part in chunks(_version_pairs(waiting or {})):
        n -= await _count(
            client,
            f"SELECT count() AS n FROM {DOCUMENTS} WHERE {outside} "
            f"AND (source_uri, version) IN {_PAIRS}",
            {**query, "pairs": list(part)},
        )
    return n


# A table as its merges leave it: FINAL on each table that replaces versions (`final`
# passes over one that replaces none), and within each partition alone, as a merge never
# joins two. A key's versions in one partition count as their newest, while a document's
# versions ingested in other months each count, since each stays stored.
_AS_MERGED: Final = {"final": 1, "do_not_merge_across_partitions_select_final": 1}


async def _count(ch: _CHClient, sql: str, params: dict[str, Any]) -> int:
    rows = await ch.query_all(sql, params, settings=_AS_MERGED)
    return int(rows[0]["n"]) if rows else 0
