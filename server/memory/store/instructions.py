"""Statements over loom.memory_instruction_refs (which memories a repository's instruction
files carry, which a review refused or kept, and each namespace's watermark), and the
locate of a repository's memories in loom.memory.

A ref is stored under its memory's identity as loom.memory holds it when a sync first
records it: a labelled memory's under its namespace's derived shadow (`naming.shadow_of`).
It stays under that name when a write moves the key between the namespace and its shadow,
which keeps the memory's id and deletes the version under the other name
(`labels.SUPERSEDED_TRACE`). So a read finds a memory's refs by its id under the name its
row is stored under, and under the other name of its namespace (`naming.key_names`) only
when the version there, at the ref's identity, is the one a move left (`_moved_sql`): a
person's kept version and the shared row beside it hold one identity and one id, both
live, and each has its own refs.

The refs table is `ReplacingMergeTree(version)`. No read filters `state` under `FINAL`: a
predicate ClickHouse moved to PREWHERE would drop the newer row before the merge and bring
the older one back, so every read selects `state` and the caller filters in Python.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from server.core import governance_journal, label_scope
from server.core.ch import statement_ceilings
from server.core.ch_errors import TOO_MANY_ROWS_CODE, error_code
from server.core.ch_params import chunks, one_of
from server.core.naming import every_key_name, key_names
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.instruction_lines import NIL_ID
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.store.code_links import erasing_orgs
from server.settings import settings

log = logging.getLogger(__name__)

TABLE = "loom.memory_instruction_refs"

# Refs `refs_for_repo` keeps of one repository under one name: far above any real
# repository, and a bound on a read every sync, plan and hide of the repository makes.
REFS_PER_NAMESPACE = 5_000


class LocateTooBroad(Exception):
    """The locate of a repository's memories passed its row ceiling."""


@dataclass(frozen=True, slots=True)
class RefRow:
    """One row of loom.memory_instruction_refs without its `org` and `repo_id`.
    `memory_id` is text; `loaded_by` a tuple, so the row can be compared and hashed."""

    namespace: str
    memory_id: str
    agent: str = ""
    user_id: str = "-"
    session_id: str = "-"
    memory_key: str = ""
    repo_name: str = ""
    path: str = ""
    content_sha8: str = ""
    state: str = "present"
    declined_sha8: str = ""
    loaded_by: tuple[str, ...] = ()
    commit: str = ""
    committed_at: int = 0
    version: int = 0

    @property
    def key(self) -> tuple[str, str]:
        return self.namespace, self.memory_id


@dataclass(frozen=True, slots=True)
class Located:
    """A key of loom.memory tagged for the repository, as its newest tagged version has it."""

    namespace: str
    agent: str
    user_id: str
    session_id: str
    memory_key: str
    memory_id: str
    tags: tuple[str, ...]
    status: str
    live: bool
    pinned: bool
    reinforcement_count: int
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class MemoryRef:
    """A memory's newest ref in one repository, for memory.get."""

    repo_id: str
    repo_name: str
    path: str
    commit: str
    state: str
    content_sha8: str
    declined_sha8: str


# The namespaces by their names before the versions are resolved, and the whole label
# condition on the newest tagged version, in HAVING, with the label columns and the writer
# it tests.
_LOCATE_SQL = """
SELECT namespace, agent, user_id, session_id, memory_key,
       argMax(memory_id, version)             AS head_id,
       argMax(tags, version)                  AS head_tags,
       argMax(status, version)                AS head_status,
       argMax(tombstoned_at IS NULL, version) AS head_live,
       argMax(pinned, version)                AS head_pinned,
       argMax(reinforcement_count, version)   AS head_reinforcement,
       max(updated_at)                        AS last_updated/*newest_label*//*newest_writer*/
FROM loom.memory
WHERE org = {{org:String}}
  AND /*key*/
  AND has(tags, {{repo:String}}){prefixes}{scope}
GROUP BY namespace, agent, user_id, session_id, memory_key
HAVING /*label*/
ORDER BY last_updated DESC
LIMIT {{cap:UInt32}}
"""


async def locate_repo_keys(
    org: str,
    namespaces: Sequence[str],
    repo_tag: str,
    *,
    scope: ReadFilters,
    prefixes: Sequence[str] = (),
    cap: int = 20_000,
    ch: _CHClient | None = None,
) -> list[Located]:
    """The keys of `namespaces` whose newest tagged version carries `repo_tag`, the most
    recently updated first, at most `cap`. With `prefixes` (each the first 13 characters
    of a memory id's text, `uuid_prefix`), only keys whose memory id starts with one.
    No `FINAL`, so the `tags` bloom filter skips granules; a later version that dropped
    the tag is caught by the caller's head check. A key whose newest tagged version the
    request's label condition leaves out is not located. Raises `LocateTooBroad` past
    `memory_instructions_locate_max_rows_to_read` rows read."""
    params: dict[str, Any] = {"org": org, "repo": repo_tag, "cap": cap}
    prefix_clause = ""
    if prefixes:
        params["prefixes"] = list(prefixes)
        prefix_clause = "\n  AND substring(toString(memory_id), 1, 13) IN {prefixes:Array(String)}"
    sql = _LOCATE_SQL.format(prefixes=prefix_clause, scope=scope_and(scope, params))
    sql = await label_scope.filled(
        sql, params, org=org, targets=namespaces, table="loom.memory", requested=False
    )
    rows = await _query_located(sql, params, ch)
    return [
        Located(
            namespace=str(r["namespace"]),
            agent=str(r["agent"]),
            user_id=str(r["user_id"]),
            session_id=str(r["session_id"]),
            memory_key=str(r["memory_key"]),
            memory_id=str(r["head_id"]),
            tags=tuple(r["head_tags"]),
            status=str(r["head_status"]),
            live=bool(r["head_live"]),
            pinned=bool(r["head_pinned"]),
            reinforcement_count=int(r["head_reinforcement"]),
            updated_at=r["last_updated"],
        )
        for r in rows
    ]


# The keys of derived shadows filed under the team or one user whose newest version still
# carries the repository's tag, is live and active, and is stored under one of the label
# sets bound for its shadow (`/*sets*/`), with that version's label set and removals: the
# repository's memories a plan leaves out because their label carries items, judged by
# their set and removals after the read. The tag finds the keys, through its bloom filter;
# then every version of each is read by its sort key, so a later version that dropped the
# tag or left the set decides. Keys, ids and label columns only, never a value.
_LOCATE_PER_ITEM_SQL = f"""
SELECT namespace, memory_key, argMax(memory_id, version) AS head_id, {label_scope.newest_label()}
FROM loom.memory
WHERE org = {{org:String}}
  AND namespace IN {{shadows:Array(String)}}
  AND (namespace, agent, user_id, session_id, memory_key) IN (
    SELECT namespace, agent, user_id, session_id, memory_key
    FROM loom.memory
    WHERE org = {{org:String}}
      AND namespace IN {{shadows:Array(String)}}
      AND has(tags, {{repo:String}})
      AND user_id IN ('-', '', {{uid:String}})/*scope*/)
GROUP BY namespace, agent, user_id, session_id, memory_key
HAVING has(argMax(tags, version), {{repo:String}})
   AND argMax(tombstoned_at IS NULL, version)
   AND argMax(status, version) = 'active'
   AND (/*sets*/)
ORDER BY max(updated_at) DESC
LIMIT {{cap:UInt32}}
"""


@dataclass(frozen=True, slots=True)
class LeftOutHead:
    """A key a plan leaves out because its newest version's label carries items: its
    shadow, key and memory id, and that version's label set and removals."""

    namespace: str
    memory_key: str
    memory_id: str
    label_set_id: int
    reach_removed: tuple[str, ...]


async def locate_per_item_keys(
    org: str,
    sets: Mapping[str, Collection[int]],
    repo_tag: str,
    *,
    user_id: str,
    scope: ReadFilters,
    cap: int,
    ch: _CHClient | None = None,
) -> list[LeftOutHead]:
    """Each key of the derived shadows `sets` names, filed under the team or `user_id`,
    inside `scope`, whose newest version carries `repo_tag`, is live and active, and is
    stored under one of its shadow's sets there; the most recently updated first, at most
    `cap`. ClickHouse's copy under either authority, as `locate_repo_keys` reads it, and
    like it raises `LocateTooBroad` past `memory_instructions_locate_max_rows_to_read` rows
    read."""
    shadows = sorted(s for s, ids in sets.items() if ids)
    if not shadows:
        return []
    params: dict[str, Any] = {
        "org": org,
        "shadows": shadows,
        "repo": repo_tag,
        "uid": user_id,
        "cap": cap,
    }
    terms = []
    for i, shadow in enumerate(shadows):
        # A shadow can hold more sets than one form field carries (`ch_params.one_of`).
        ids, bound = one_of("label_set_id", sorted(sets[shadow]), f"i{i}", of="UInt64")
        params[f"s{i}"] = shadow
        params |= bound
        terms.append(f"(namespace = {{s{i}:String}} AND {ids})")
    sql = _LOCATE_PER_ITEM_SQL.replace("/*scope*/", scope_and(scope, params)).replace(
        "/*sets*/", " OR ".join(terms)
    )
    rows = await _query_located(sql, params, ch)
    return [
        LeftOutHead(
            namespace=str(r["namespace"]),
            memory_key=str(r["memory_key"]),
            memory_id=str(r["head_id"]),
            label_set_id=int(r["label_set_id"]),
            reach_removed=tuple(r["reach_removed"] or ()),
        )
        for r in rows
    ]


async def _query_located(
    sql: str, params: dict[str, Any], ch: _CHClient | None
) -> list[dict[str, Any]]:
    """A locate's rows, read under `memory_instructions_locate_max_rows_to_read`; raises
    `LocateTooBroad` past it."""
    ceiling = settings.memory_instructions_locate_max_rows_to_read
    try:
        with statement_ceilings(max_rows_to_read=ceiling):
            return await (ch or _default_client()).query_all(sql, params)
    except Exception as e:
        if error_code(e) == TOO_MANY_ROWS_CODE:
            raise LocateTooBroad from e
        raise


# The refs of the names a caller reads, in sort-key order and at most `cap` a name
# (`LIMIT BY`), so no name's refs push another's out of the read, a cut past the cap is
# the same rows every time, and a name that keeps any row keeps its watermark (the
# all-zero memory id sorts first). `{of_ids}` adds the refs of every other name whose
# memory id starts with one of the ids a sync names, and `{ids_first}` sorts those refs
# first within each name, so the cut keeps them (the sync names the all-zero id too, so a
# watermark still comes first); `{scope}` binds a narrowed read scope. Every version of a
# ref copies its memory's user and session, so that filter keeps the same rows whether
# ClickHouse applies it before `FINAL` merges the versions or after.
_REFS_FOR_REPO_SQL = """
SELECT namespace, memory_id, agent, user_id, session_id, memory_key, repo_name, path,
       content_sha8, state, declined_sha8, loaded_by, commit, committed_at, version
FROM loom.memory_instruction_refs FINAL
WHERE org = {{org:String}} AND repo_id = {{repo:String}}
  AND (namespace IN {{names:Array(String)}}{of_ids}){scope}
ORDER BY namespace{ids_first}, memory_id
LIMIT {{cap:UInt32}} BY namespace
"""
_REFS_OF_IDS = " OR substring(toString(memory_id), 1, 13) IN {ids:Array(String)}"
_IDS_FIRST = ", substring(toString(memory_id), 1, 13) NOT IN {ids:Array(String)}"


@dataclass(frozen=True, slots=True)
class RepoRefs:
    """A repository's refs as `refs_for_repo` reads them, keyed by (namespace, memory_id),
    and the names that hold more than `REFS_PER_NAMESPACE`: of each, only the refs of the
    ids asked for and its first others in memory-id order, `REFS_PER_NAMESPACE` in all,
    are in `refs`."""

    refs: dict[tuple[str, str], RefRow]
    over: frozenset[str] = frozenset()


async def refs_for_repo(
    org: str,
    repo_id: str,
    names: Collection[str],
    *,
    ids: Collection[str] = (),
    scope: ReadFilters | None = None,
    ch: _CHClient | None = None,
) -> RepoRefs:
    """Every ref of the repository under `names`, watermark rows included, and with `ids`
    (each the first 13 characters of a memory id's text, `uuid_prefix`) the refs of every
    other name whose memory id starts with one of them. Under `scope` only the refs of
    rows it reads (`read_scope.scope_and`), so a narrowed scope leaves out watermark rows.
    A key-prefix read under `FINAL` when no id is given; with ids it reads the
    repository's whole range. Each name keeps at most `REFS_PER_NAMESPACE` refs, whatever
    another name holds, and one past it is named in `over`: the caller decides what an
    answer past the cap is. The refs of `ids` come first in each name, so the cut drops
    none of them while they number fewer than the cap. No names and no ids read nothing."""
    if not names and not ids:
        return RepoRefs({})
    params: dict[str, Any] = {
        "org": org,
        "repo": repo_id,
        "names": sorted(set(names)),
        "cap": REFS_PER_NAMESPACE + 1,
    }
    if ids:
        params["ids"] = sorted(set(ids))
    sql = _REFS_FOR_REPO_SQL.format(
        of_ids=_REFS_OF_IDS if ids else "",
        ids_first=_IDS_FIRST if ids else "",
        scope=scope_and(scope, params) if scope is not None else "",
    )
    rows = await (ch or _default_client()).query_all(sql, params)
    kept: dict[str, int] = {}
    over: set[str] = set()
    refs: dict[tuple[str, str], RefRow] = {}
    for r in rows:
        namespace = str(r["namespace"])
        kept[namespace] = kept.get(namespace, 0) + 1
        if kept[namespace] > REFS_PER_NAMESPACE:
            over.add(namespace)
            continue
        ref = RefRow(
            namespace=namespace,
            memory_id=str(r["memory_id"]),
            agent=str(r["agent"]),
            user_id=str(r["user_id"]),
            session_id=str(r["session_id"]),
            memory_key=str(r["memory_key"]),
            repo_name=str(r["repo_name"]),
            path=str(r["path"]),
            content_sha8=str(r["content_sha8"]),
            state=str(r["state"]),
            declined_sha8=str(r["declined_sha8"]),
            loaded_by=tuple(r["loaded_by"]),
            commit=str(r["commit"]),
            committed_at=int(r["committed_at"]),
            version=int(r["version"]),
        )
        refs[ref.key] = ref
    if over:
        log.warning(
            "instruction refs: repository %s holds more than %d under a name",
            repo_id,
            REFS_PER_NAMESPACE,
        )
    return RepoRefs(refs, frozenset(over))


def _moved_sql(refs: str) -> str:
    """The (namespace, memory id) of each version a move left (`SUPERSEDED_TRACE`) at the
    identity of a ref `refs` selects: the head of each ref's identity, read under `FINAL`
    by the whole sorting key, deleted by the write that moved the key to the other name
    of its namespace with its id."""
    return f"""
SELECT namespace, memory_id
FROM loom.memory FINAL
PREWHERE (org, namespace, agent, user_id, session_id, memory_key) IN (
    SELECT org, namespace, agent, user_id, session_id, memory_key
    FROM loom.memory_instruction_refs
    WHERE {refs})
WHERE tombstoned_at IS NOT NULL AND source_trace = {{ref_moved:String}}
"""


# `argMax`, not `FINAL`: the bloom filter on `memory_id` then skips granules inside the
# org's range. `namespace` is in the predicate and the group: a restored namespace keeps
# memory ids, so another namespace's refs must not show. `moved`: the version under the
# ref's name is the one a move left, so the memory lives on under the other name.
_REFS_WHERE = (
    "org = {org:String} AND namespace IN {nss:Array(String)} AND memory_id IN {ids:Array(UUID)}"
)
_REFS_FOR_MEMORIES_SQL = f"""
SELECT repo_id, namespace, memory_id,
       argMax(repo_name, version)     AS last_repo_name,
       argMax(path, version)          AS last_path,
       argMax(commit, version)        AS last_commit,
       argMax(state, version)         AS last_state,
       argMax(content_sha8, version)  AS last_sha8,
       argMax(declined_sha8, version) AS last_declined_sha8,
       (namespace, memory_id) IN ({_moved_sql(_REFS_WHERE)}) AS moved
FROM loom.memory_instruction_refs
WHERE {_REFS_WHERE}
GROUP BY repo_id, namespace, memory_id
LIMIT 10000
"""


def _other_name(namespace: str) -> str:
    """The other name of `namespace`'s target (`naming.key_names`): its derived shadow, or
    the target of a shadow."""
    return next(n for n in key_names(namespace) if n != namespace)


async def refs_for_memories(
    org: str, keys: Collection[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], list[MemoryRef]]:
    """Each memory's newest ref per repository, keyed by (namespace, memory id) as `keys`
    name them, the name a served row is stored under and its id. A ref is the memory's
    under the name it is stored under, or under the other name of its namespace
    (`naming.key_names`) when the version under its own name is the one a move left
    (`_moved_sql`): it stays under the name its key was synced in, and a write moves the
    key between a namespace and its derived shadow with its id. A live version under the
    other name that no move left is another version of the key (a person's kept version
    beside its shared one), whose refs are its own. Another namespace's ref of the id is
    not the memory's. An undone decline (a `declined` row with no hash) is left out: no
    reader shows it. One statement, whatever the refs hold. The heads are ClickHouse's:
    under the Postgres authority, a move the projection has not taken yet shows the refs
    beside the version it left until it does."""
    wanted = set(keys)
    if not wanted:
        return {}
    rows = await (ch or _default_client()).query_all(
        _REFS_FOR_MEMORIES_SQL,
        {
            "org": org,
            "nss": every_key_name(ns for ns, _ in wanted),
            "ids": sorted({mid for _, mid in wanted}),
            "ref_moved": SUPERSEDED_TRACE,
        },
    )
    out: dict[tuple[str, str], list[MemoryRef]] = {}
    for r in rows:
        namespace = str(r["namespace"])
        key = (_other_name(namespace) if r["moved"] else namespace, str(r["memory_id"]))
        state, sha8 = str(r["last_state"]), str(r["last_sha8"])
        if key not in wanted or (state == "declined" and not sha8):
            continue
        out.setdefault(key, []).append(
            MemoryRef(
                repo_id=str(r["repo_id"]),
                repo_name=str(r["last_repo_name"]),
                path=str(r["last_path"]),
                commit=str(r["last_commit"]),
                state=state,
                content_sha8=sha8,
                declined_sha8=str(r["last_declined_sha8"]),
            )
        )
    return out


# The groups of the refs of the namespace or its derived shadow (`ref_names`,
# `naming.key_names`) whose newest row in some repository is in one of `ref_states`, by
# repository, name and memory id. `argMax`, not `FINAL`, and the state is tested after
# the merge (`HAVING`), so an older row never stands in for a newer one. A `declined` row
# with no hash is an undone decline and never matches; a watermark row's `synced` state
# is never asked for.
_REF_STATES_GROUPS = """GROUP BY repo_id, namespace, memory_id
HAVING toString(argMax(state, version)) IN {ref_states:Array(String)}
   AND (argMax(state, version) != 'declined' OR argMax(content_sha8, version) != '')
"""

# memory.list's `instruction_state` filter: the (namespace, memory id) of each row whose
# memory has a ref in one of `ref_states` (`_REF_STATES_GROUPS`). A ref names the row under
# its own name, or the row under the other name when the version under its own name is
# the one a move left (`_moved_sql`), as `refs_for_memories` reads it, so the version a
# move left is never listed for a ref and the shared row beside a person's kept version
# is not listed for the kept version's ref. The list's own label condition admits the row
# or leaves it out. The list, its counts and the score order read it as a subquery
# (`reads.memory_id_where`), so the set stays in ClickHouse however large it is: a bound
# id list stops fitting one form field at about 3,000 ids (`server/core/ch_params.py`).
_REF_NAMES = "org = {org:String} AND namespace IN {ref_names:Array(String)}"
REF_STATE_KEYS_SQL = f"""
SELECT if((namespace, memory_id) IN ({_moved_sql(_REF_NAMES)}),
          arrayFirst(n -> n != namespace, {{ref_names:Array(String)}}), namespace),
       memory_id
FROM loom.memory_instruction_refs
WHERE {_REF_NAMES}
{_REF_STATES_GROUPS}"""


async def any_memory_in_state(
    org: str, namespace: str, ref_states: Sequence[str], *, ch: _CHClient | None = None
) -> bool:
    """Whether some memory of the namespace or its derived shadow has its newest ref in one
    of `ref_states` (`_REF_STATES_GROUPS`), so a list that would match none reads nothing in
    loom.memory. It reads the refs whatever the request's label scope serves: a ref of a
    row the list's label condition leaves out sends the list on to loom.memory, where that
    row is not read, so a list whose answer notes what the request's per-item scope leaves
    out or asks for does not ask (`query._notes_left_out`): its answer would tell the two
    apart."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT memory_id FROM loom.memory_instruction_refs WHERE {_REF_NAMES}\n"
        f"{_REF_STATES_GROUPS}LIMIT 1",
        {"org": org, "ref_names": key_names(namespace), "ref_states": list(ref_states)},
    )
    return bool(rows)


async def org_has_refs(org: str, *, ch: _CHClient | None = None) -> bool:
    """Whether the org holds any ref: an org that never synced reads no ref anywhere."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT 1 AS one FROM {TABLE} WHERE org = {{org:String}} LIMIT 1", {"org": org}
    )
    return bool(rows)


async def insert_refs(
    org: str, repo_id: str, rows: Sequence[RefRow], *, ch: _CHClient | None = None
) -> None:
    """Write `rows` for the repository; `observed_at` takes its default. Where the org had a
    recent erasure, the refs just written of memories gone from loom.memory are deleted
    again: a sync that read before the erasure's `code_links.delete` step would otherwise
    bring back what it removed."""
    if not rows:
        return
    ch = ch or _default_client()
    await ch.insert(
        TABLE,
        [
            {**asdict(r), "org": org, "repo_id": repo_id, "loaded_by": list(r.loaded_by)}
            for r in rows
        ],
    )
    with governance_journal.not_journalled("erasure.fence"):
        await _drop_refs_of_erased(ch, org, repo_id, rows)


async def _drop_refs_of_erased(
    ch: _CHClient, org: str, repo_id: str, rows: Sequence[RefRow]
) -> None:
    """Delete the refs `rows` wrote whose memory has no row left in its namespace of
    loom.memory, when the org has an erasure not finished or finished in the last day
    (`erasing_orgs`). Only versions up to the newest one written go, so a ref another sync
    wrote since, at a higher version, stays for that sync's own check. Watermark rows name
    no memory and stay."""
    written = {r.key: r.version for r in rows if r.memory_id != NIL_ID}
    if not written or not await erasing_orgs(ch, [org]):
        return
    left = await query_all_sliced(
        ch,
        "SELECT DISTINCT namespace, toString(memory_id) AS mid FROM loom.memory "
        "WHERE org = {org:String} AND namespace IN {nss:Array(String)} "
        "AND memory_id IN {ids:Array(UUID)}",
        {
            "org": org,
            "nss": sorted({ns for ns, _ in written}),
            "ids": sorted({mid for _, mid in written}),
        },
        "ids",
    )
    gone = sorted(written.keys() - {(str(r["namespace"]), str(r["mid"])) for r in left})
    if not gone:
        return
    upto = max(written[key] for key in gone)
    for part in chunks(gone):
        await ch.execute(
            "DELETE FROM loom.memory_instruction_refs WHERE org = {org:String} "
            "AND repo_id = {repo:String} "
            "AND (namespace, memory_id) IN {keys:Array(Tuple(String, UUID))} "
            "AND version <= {upto:UInt64} SETTINGS lightweight_deletes_sync = 2",
            params={"org": org, "repo": repo_id, "keys": part, "upto": upto},
        )
