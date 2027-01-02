"""The memories of `loom.memory` that search hits name, by which a read keeps the evidence
links of those memories alone, and the latest row of each link (`latest_links_sql`), which
such a read judges a link by. A key repeats across users, agents and sessions, and
`loom.memory_belief_sources` has no identity or label columns, so a read by key alone answers
for other rows too: the deep pass of memory.ask, `bodies="source"`, memory.evidence and the
evidence support count read links through the terms, and they and the evidence count of
memory.backlinks read each link's latest row."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final, NamedTuple

from server.core import label_scope, naming
from server.memory.api.models_search import MemorySearchInput
from server.memory.app.search.sql import _read_scope_where
from server.memory.domain.search_sql import agent_filter
from server.memory.domain.search_types import hit_row_key, names_row
from server.memory.store.sql import probationary_sql

# The table the terms read, whose rows name their writer (`fill_terms`).
MEMORIES: Final = "loom.memory"


class MemoryTerm(NamedTuple):
    """One condition on `loom.memory`, the `GROUP BY` of the memories it reads, and the
    expression that gives a memory's name as its hit does (`memory_name`)."""

    where: str
    one_memory: str
    name: str


# The versions of one memory, as a `GROUP BY`. A row written again after its delete has a new
# `memory_id`: named by its identity, it is the memory of its newest version, and the deleted
# one's links stay closed. A cited memory is the one whose id its record names.
_BY_IDENTITY = "namespace, agent, user_id, session_id, memory_key"
_BY_ID = "namespace, memory_id, memory_key"
# The rows named by their identity and key, bound as `{rows:...}`.
_NAMED_ROWS = (
    "(agent, user_id, session_id, memory_key)"
    " IN {rows:Array(Tuple(String, String, String, String))}"
)


def names_memory(hit: Any) -> bool:
    """Whether a hit names a memory: a computed row, an entity summary and an injected chunk
    name none."""
    return names_row(hit) or getattr(hit, "_record_parent", None) is not None


def memory_name(hit: Any, namespace: str = "") -> tuple[str, ...]:
    """How a hit that `names_memory` names it, its namespace first: by identity and key, or
    for a typed record by the id it cites, else by its writer's row of its key, less the
    agent of a writer that named none. A name by key ends in the key."""
    row = hit_row_key(hit, namespace)
    if names_row(hit):
        return row
    memory_id, agent, *who = hit._record_parent
    if memory_id:
        return row.namespace, memory_id
    return row.namespace, *([agent] if agent else []), *who, row.memory_key


def memory_terms(
    hits: Sequence[Any], search_input: MemorySearchInput, params: dict[str, Any]
) -> tuple[list[MemoryTerm], list[MemoryTerm], dict[str, list[str]]]:
    """The rows of loom.memory that `hits` are, as one term for each way a hit names its
    row (`memory_name`), so that each is read by its own index: the terms that name rows by
    the hit's own key, then the term of the cited memories. A cited id, and a writer that
    named no agent, do not say whose row the search could serve, so there its own agent,
    user and session filters bind the read too. Beside them, each cited memory's id with the
    keys of the records that cite it."""
    rows: set[tuple[str, ...]] = set()
    cited: dict[str, list[str]] = {}
    agentless: set[tuple[str, ...]] = set()
    for h in hits:
        match memory_name(h)[1:]:
            case (memory_id,):
                cited.setdefault(memory_id, []).append(h.memory_key)
            case (_, _, _) as name:
                agentless.add(name)
            case name:
                rows.add(name)
    asked = asked_filters(search_input, params) if cited or agentless else []
    by_key: list[MemoryTerm] = []
    by_id: list[MemoryTerm] = []
    if rows:
        by_key.append(rows_term(sorted(rows), params))
    if cited:
        params["cited"] = sorted(cited)
        of_id = " AND ".join(["memory_id IN {cited:Array(UUID)}", *asked])
        by_id.append(MemoryTerm(of_id, _BY_ID, "[namespace, toString(memory_id)]"))
    if agentless:
        params["agentless"] = sorted(agentless)
        of_writer = " AND ".join(
            [
                "(user_id, session_id, memory_key)"
                " IN {agentless:Array(Tuple(String, String, String))}",
                *asked,
            ]
        )
        by_key.append(
            MemoryTerm(of_writer, _BY_IDENTITY, "[namespace, user_id, session_id, memory_key]")
        )
    return by_key, by_id, cited


def asked_filters(search_input: MemorySearchInput, params: dict[str, Any]) -> list[str]:
    """The search's own agent, user and session filters on `loom.memory`, which bind a read
    of a memory a hit does not name by its own identity and key."""
    asked = _read_scope_where(search_input, params, alias="")
    if agent := agent_filter(search_input.agent):
        params["agent"] = agent
        asked.append("agent = {agent:String}")
    return asked


def key_term(memory_key: str, params: dict[str, Any]) -> MemoryTerm:
    """Every memory at `memory_key`, one per identity under each name the read reads, named
    by that name: memory.backlinks counts the links of those the request is served."""
    params["key"] = memory_key
    return MemoryTerm("memory_key = {key:String}", _BY_IDENTITY, "[namespace]")


def copy_source_term(
    copies: Sequence[tuple[str, str]], search_input: MemorySearchInput, params: dict[str, Any]
) -> MemoryTerm:
    """The memory of the row each served `loom.shared` copy (`copies`, as `(namespace,
    memory_key)`) was promoted from: the row its newest version's first `promoted_from`
    entry names (`domain.promotion_source`), in the copy's own namespace, read like a cited
    memory under the search's own filters (`asked_filters`), and the memory of that row's
    newest version while that version is live (`memories_sql`'s `live`): no search serves
    a row whose newest version there is a tombstone, as a delete or a revision under a
    label leaves it, and a later live version serves it again, a restored memory or, after
    a set, the new one. A copy whose newest version is deleted, or whose entry is missing
    or names another organization or namespace, names none, and one promoted again after
    a demote names its source again. The term's `name` is the memory's namespace alone,
    since the entry names the row exactly."""
    params["copies"] = sorted(set(copies))
    source = """(namespace, agent, user_id, session_id, memory_key) IN (
                        SELECT namespace, entry[3], entry[4], entry[5],
                               arrayStringConcat(arraySlice(entry, 6), '/')
                        FROM (
                            SELECT namespace,
                                   splitByChar('/', argMax(promoted_from, version)[1]) AS entry,
                                   argMax(tombstoned_at IS NOT NULL, version) AS deleted
                            FROM loom.shared
                            WHERE org = {org:String}
                              AND (namespace, memory_key) IN {copies:Array(Tuple(String, String))}
                            GROUP BY namespace, memory_key
                        )
                        WHERE NOT deleted AND length(entry) >= 6
                          AND entry[1] = {org:String} AND entry[2] = namespace
                          AND arrayStringConcat(arraySlice(entry, 6), '/') != ''
                    )"""
    where = " AND ".join([source, *asked_filters(search_input, params)])
    return MemoryTerm(where, _BY_IDENTITY, "[namespace]")


def rows_term(rows: Sequence[tuple[str, ...]], params: dict[str, Any]) -> MemoryTerm:
    """The term of the memories of `rows`, each an `(agent, user_id, session_id, key)`, as
    a hit names its row: the memory of the newest version of each identity's key."""
    params["rows"] = list(rows)
    return MemoryTerm(_NAMED_ROWS, _BY_IDENTITY, f"[{_BY_IDENTITY}]")


def memories_sql(
    terms: Sequence[MemoryTerm],
    in_scope: str,
    *,
    named: bool = False,
    held: bool = False,
    live: bool = False,
) -> str:
    """The key and newest id (`mid`) of each memory `terms` read, whose newest version the
    request's label condition admits, inside a narrowed read's predicates (`in_scope`);
    `named` adds the memory's `name`, `held` whether that version is an `external` row no
    attestation covers (`probationary_sql`), and `live` keeps a memory only while that
    version is not a tombstone, which a delete and a revision under a label leave under
    the name, whatever tombstones earlier versions carry. The statement is filled by
    `fill_terms`."""
    probation = f", argMax({probationary_sql()}, version) AS held" if held else ""
    newest = "/*newest_label*//*newest_writer*/"
    # argMax skips NULLs: take it over the flag, or a restored row reads deleted.
    alive = " AND argMax(tombstoned_at IS NOT NULL, version) = 0" if live else ""
    return " UNION ALL ".join(
        f"""
                    SELECT memory_key, argMax(memory_id, version) AS mid{more}{newest}
                    FROM {MEMORIES}
                    WHERE org = {{org:String}} AND /*key*/ AND {term.where}{in_scope}
                    GROUP BY {term.one_memory}
                    HAVING /*label*/{alive}"""
        for term in terms
        for more in [(f", {term.name} AS name" if named else "") + probation]
    )


def latest_links_sql(columns: str, where: str) -> str:
    """`columns` of the latest row of each organization, name, key and turn of
    `loom.memory_belief_sources` among the rows `where` selects: the merge, done in the read.
    The table is a ReplacingMergeTree(created_at) keyed (org, namespace, memory_key,
    evidence_id), with no memory id in its key, and a capture links every row of a key it
    wrote or adopted to the same turns, so a later row of another memory of the key replaces
    a memory's link to a turn, and a later live row ends a tombstone. `LIMIT 1 BY` the whole
    table key after `ORDER BY created_at DESC` keeps the row a merge keeps whenever the rows
    carry different seconds, never collapses the links of two organizations, and reads the
    granules `where` selects in the key's order. `created_at` is whole
    seconds and a tombstone wins a tie: a live row written in the same second as its
    tombstone reads closed whichever came last, where a merge keeps the one written last, and
    of two live rows of one second the read keeps the first it meets until a merge keeps the
    one written last. A caller tests the memory and the tombstone outside, on the rows kept:
    a test inside would keep a row a later one replaced."""
    return f"""
            SELECT {columns}
            FROM loom.memory_belief_sources
            WHERE {where}
            ORDER BY org, namespace, memory_key, evidence_id, created_at DESC,
                     tombstoned_at IS NOT NULL DESC
            LIMIT 1 BY org, namespace, memory_key, evidence_id"""


def terms_names(scope: label_scope.LabelScope) -> list[str]:
    """The names a read of the terms under `scope` reads memories of, as `fill_terms`
    renders its condition (`label_scope.read_names`): the targets, and each shadow whose
    sets the request reads, on any row or on the rows the reader wrote alone."""
    return label_scope.read_names(label_scope.without_requested(scope), table=MEMORIES)


def fill_terms(sql: str, scope: label_scope.LabelScope, params: dict[str, Any]) -> str:
    """`sql`, built of the terms, with the request's label condition under `scope` filled
    on `MEMORIES`, whose rows name their writer: a shadow's set the request reads on the
    reader's own rows alone (`LabelScope.own_only`) admits a memory whose newest version the
    reader wrote, as the search legs that serve such a row admit it, by the writer
    `/*newest_writer*/` selects. The condition admits no version an open publication
    request lets in (`label_scope.without_requested`): no search serves one, and a read
    that tests the condition once it has grouped a memory's versions cannot name it."""
    return label_scope.fill(sql, label_scope.without_requested(scope), params, table=MEMORIES)


def link_names(name: str) -> list[str]:
    """The names a memory's links, or a link's turn, stored beside `name` can be stored
    in: `name` itself first, and for a derived shadow its target, whose rows every reader
    of the shadow reads; a target reaches no name of its shadow. A memory id is one
    logical row across a target and its shadow, so a memory captured unlabelled and then
    revised under a label holds its next version in the shadow under the same id, while
    the links and turns of its earlier versions stay in the target. A capture no per-item
    read attributes that restates a key whose live version is labelled stores the fact
    and its link in the shadow and its turns in the target. The target's links are
    followed by the ids of the memories read under `name`, never by identity, so another
    row of the target with the same key opens none."""
    target = naming.target_of(name)
    return [name] if target == name else [name, target]


def link_turns(namespace: str, evidence_id: str) -> list[tuple[str, str]]:
    """Where the turn a link stored under `namespace` names can be stored, as
    `(namespace, evidence_id)`, the link's own name first (`link_names`)."""
    return [(name, evidence_id) for name in link_names(namespace)]
