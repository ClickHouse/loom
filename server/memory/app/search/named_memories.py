"""The memories of `loom.memory` that search hits name, and the condition that keeps the
evidence links of those memories alone. A key repeats across users, agents and sessions, and
`loom.memory_belief_sources` has no identity or label columns, so a read by key alone answers
for other rows too: the deep pass of memory.ask and `bodies="source"` read links through it."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, NamedTuple

from server.memory.api.models_search import MemorySearchInput
from server.memory.app.search.sql import _read_scope_where
from server.memory.domain.search_sql import agent_filter
from server.memory.domain.search_types import hit_row_key, names_row
from server.memory.store.sql import probationary_sql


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


def names_memory(hit: Any) -> bool:
    """Whether a hit names a memory: a computed row, an entity summary and an injected chunk
    name none."""
    return names_row(hit) or getattr(hit, "_record_parent", None) is not None


def memory_name(hit: Any, namespace: str = "") -> tuple[str, ...]:
    """How a hit that `names_memory` names it, its namespace first: by identity and key, or
    for a typed record by the id it cites, else by its writer's row of its key, less the
    agent of a writer that named none."""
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
    asked: list[str] = []
    if cited or agentless:
        asked = _read_scope_where(search_input, params, alias="")
        if agent := agent_filter(search_input.agent):
            params["agent"] = agent
            asked.append("agent = {agent:String}")
    by_key: list[MemoryTerm] = []
    by_id: list[MemoryTerm] = []
    if rows:
        params["rows"] = sorted(rows)
        named = (
            "(agent, user_id, session_id, memory_key)"
            " IN {rows:Array(Tuple(String, String, String, String))}"
        )
        by_key.append(MemoryTerm(named, _BY_IDENTITY, f"[{_BY_IDENTITY}]"))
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


def memories_sql(
    terms: Sequence[MemoryTerm], in_scope: str, *, named: bool = False, held: bool = False
) -> str:
    """The key and newest id (`mid`) of each memory `terms` read, whose newest version the
    request's label condition admits, inside a narrowed read's predicates (`in_scope`);
    `named` adds the memory's `name`, and `held` whether that version is an `external` row
    no attestation covers (`probationary_sql`)."""
    probation = f", argMax({probationary_sql()}, version) AS held" if held else ""
    return " UNION ALL ".join(
        f"""
                    SELECT memory_key, argMax(memory_id, version) AS mid{more}/*newest_label*/
                    FROM loom.memory
                    WHERE org = {{org:String}} AND /*key*/ AND {term.where}{in_scope}
                    GROUP BY {term.one_memory}
                    HAVING /*label*/"""
        for term in terms
        for more in [(f", {term.name} AS name" if named else "") + probation]
    )


def links_of(terms: Sequence[MemoryTerm], in_scope: str, *, held: bool = False) -> str:
    """The condition that a link belongs to a memory `terms` read, under that memory's key;
    with `held`, to one of them that memory.ask's probation holds (`memories_sql`)."""
    if not terms:
        return "false"
    only = " WHERE held" if held else ""
    return f"""(memory_key, memory_id) IN (
                SELECT memory_key, mid FROM ({memories_sql(terms, in_scope, held=held)}
                ){only}
              )"""
