"""Belief-source support counts: of a memory.search hit pool, and of the memories at one
key (memory.backlinks)."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from server.core import label_scope, request_work
from server.core.ch import decision_reads, get_client, sequential_reads
from server.core.naming import is_shadow, target_of, target_sql
from server.core.repo_base import _CHClient
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import scope_and
from server.memory.api.models_search import MemorySearchInput
from server.memory.app.search.named_memories import (
    MemoryTerm,
    copy_source_term,
    fill_terms,
    key_term,
    latest_links_sql,
    link_names,
    memories_sql,
    memory_name,
    memory_terms,
    names_memory,
    terms_names,
)
from server.memory.domain.search_types import hit_row, is_shared_row

# The hits whose own key names no stored memory, so no link is stored under it: a
# conversation chunk (`chunk:<session>:<n>`) and a current-state observation
# (`observation:<attr>`). Both read the identity of a row, so `names_memory` holds.
_KEYED_APART = frozenset({"chunk", "observation"})


@contextmanager
def _counted_reads(linked: Sequence[str]) -> Iterator[None]:
    """The read of a count of the links stored under the names `linked`: at sequential
    consistency with the decision settings when one of them is a derived shadow, as the
    readers that serve the links' turns read (docs/architecture/labels.md). A write that
    stores a memory's id in its shadow under a label admitting more readers retires the
    links there first (`apart_turns.retire_links_of`), and a replica that trails the
    retirement would count them beside that version. A retirement tombstones links under a
    shadow's name alone, so a count under targets alone reads plainly and costs no sync.
    `linked` comes of the rows a caller is served or the sets its labels read."""
    if not any(is_shadow(name) for name in linked):
        yield
        return
    with sequential_reads(), decision_reads():
        yield


def _served_sql(
    terms: Sequence[MemoryTerm], in_scope: str, *, live: bool = False, where: str = ""
) -> str:
    """The `(link_name, memory_key, mid)` of each memory `terms` read (`memories_sql`, with
    its `live`) that `where` keeps, once under the name it is stored in and once under that
    name's target: a memory's links are stored under its name and, for a derived shadow,
    the target (`named_memories.link_names`)."""
    return f"""
                    SELECT link_name, memory_key, mid
                    FROM ({memories_sql(terms, in_scope, named=True, live=live)}
                    )
                    ARRAY JOIN [name[1], {target_sql("name[1]")}] AS link_name{where}"""


# How memory.backlinks' count tests each link's memory against `served`, which holds every
# identity of a key: a set built once, since a scan, one pass over the array per link,
# would grow with the square of the identities.
_SET = "(namespace, memory_key, link_memory) IN (SELECT arrayJoin(served))"

# The columns of a link the counts read, and for memory.backlinks' count the links of the
# served memories' keys under each name they can be stored in.
_LINK_COLUMNS = (
    "namespace, memory_key, memory_id AS link_memory, evidence_id,"
    " tombstoned_at IS NOT NULL AS tombstoned"
)
_LINKS_OF_SERVED = (
    "org = {org:String} AND namespace IN {linked:Array(String)}"
    " AND (namespace, memory_key) IN (SELECT arrayJoin(arrayMap(link -> (link.1, link.2), served)))"
)


def _count_sql(served: str) -> str:
    """The count of the distinct turns named by the live links of the memories `served`
    selects as `(link_name, memory_key, mid)`. A key repeats across writers and versions
    and the link table has no identity or label column, so a link is followed by the
    memory's id, and a link of another row of a key counts for no memory `served` does not
    select. The link table keeps one row per key and turn, so each link is judged by its
    latest row, as a merge keeps it (`named_memories.latest_links_sql`): the memory that
    row names, and whether that row is a tombstone, which ends the link."""
    return f"""
        WITH (
            SELECT groupUniqArray((link_name, memory_key, mid))
            FROM ({served}
            )
        ) AS served
        SELECT uniqExact(evidence_id) AS n
        FROM ({latest_links_sql(_LINK_COLUMNS, _LINKS_OF_SERVED)}
        )
        WHERE NOT tombstoned AND {_SET}
    """


def _served_array(alias: str, served: str) -> str:
    """The `(link_name, memory_key, mid)` of each memory `served` selects, as the scalar
    `alias`."""
    return f"""(
            SELECT groupUniqArray((link_name, memory_key, mid))
            FROM ({served}
            )
        ) AS {alias}"""


def _support_sql(
    by_key: Sequence[MemoryTerm],
    cited: Sequence[MemoryTerm],
    copied: Sequence[MemoryTerm],
    in_scope: str,
) -> str:
    """The count of the live links of the memories the hits name, read the way `memory.ask`'s
    deep pass reads them: a memory whose newest version the request's label condition
    admits, inside a narrowed read's predicates (`in_scope`, `memories_sql`). A memory a hit
    names by its key (`by_key`) or by the id it cites (`cited`) is the one under the name
    the hit's row is stored in (`names`), its links read under that name and, for a derived
    shadow, the target (`_served_sql`); the memory a shared copy was promoted from
    (`copied`) is named exactly by its entry, in the copy's namespace, while its newest
    version there is live. The statement is filled by `fill_terms`.

    The live links are read first (`live`, one entry a memory with its count of links): at
    the names and keys the hits name by key (`pairs`), and at those of the cited and copied
    memories, which come of their rows. Each is judged by its latest row, as a merge keeps
    it (`named_memories.latest_links_sql`). The memories named by key are then judged only
    at a key that holds one. A key is part of every term's `GROUP BY`, so that drops whole
    memories, each at a key no live link can count for, and leaves every other memory's
    newest version and label test as they were: the count is the one a read of every
    named memory gives."""
    hit_names = """
                    WHERE name IN {names:Array(Array(String))}"""
    sources = [_served_sql(cited, in_scope, where=hit_names)] if cited else []
    if copied:
        sources.append(f"""
                    SELECT name[1] AS link_name, memory_key, mid
                    FROM ({memories_sql(copied, in_scope, named=True, live=True)}
                    )""")
    scalars: list[str] = []
    pairs = "{pairs:Array(Tuple(String, String))}"
    if sources:
        scalars.append(_served_array("cited", " UNION ALL ".join(sources)))
        cited_pairs = "arrayMap(link -> (link.1, link.2), cited)"
        pairs = f"(SELECT arrayJoin(arrayConcat({pairs}, {cited_pairs})))"
    links = (
        "org = {org:String} AND namespace IN {linked:Array(String)}"
        f" AND (namespace, memory_key) IN {pairs}"
    )
    scalars.append(f"""(
            SELECT groupArray((namespace, memory_key, link_memory, n))
            FROM (
                SELECT namespace, memory_key, link_memory, count() AS n
                FROM ({latest_links_sql(_LINK_COLUMNS, links)}
                )
                WHERE NOT tombstoned
                GROUP BY namespace, memory_key, link_memory
            )
        ) AS live""")
    if by_key:
        at_links = " AND memory_key IN (SELECT arrayJoin(live).2)"
        linked = [term._replace(where=term.where + at_links) for term in by_key]
        scalars.append(_served_array("served", _served_sql(linked, in_scope, where=hit_names)))
    counted = " OR ".join(
        f"has({alias}, (link.1, link.2, link.3))"
        for alias, used in (("cited", sources), ("served", by_key))
        if used
    )
    return f"""
        WITH {", ".join(scalars)}
        SELECT arraySum(link -> if({counted}, link.4, 0), live) AS n
    """


def _key_support_sql(term: MemoryTerm, in_scope: str) -> str:
    """The count of the distinct turns named by the live links of the live memories at one
    key (`key_term`) the request is served (`_count_sql`): of each identity of the key
    under each name the request's label condition reads, the memory of its newest version
    while the condition admits that version, inside a narrowed read's predicates
    (`in_scope`), and it is no tombstone, which a delete and a revision under a label leave
    (`memories_sql`'s `live`). A shadow memory's links are read under the shadow and the
    target (`_served_sql`), where the earlier versions of a memory revised under a label
    keep theirs. The statement is filled by `fill_terms`. Every identity of the key is
    served, so the links' memories are tested against a set (`_SET`). It counts each turn
    once, however many of those names and memories link it; `memory.evidence` lists a
    memory's turn once across both names."""
    return _count_sql(_served_sql([term], in_scope, live=True))


async def _evidence_support_count(input: MemorySearchInput, hits: Sequence[Any]) -> int:
    """The live belief sources of the memories `hits` name (`_support_sql`): a row hit its
    own memory, a record hit the memory it cites or its writer's row, and a shared copy the
    memory it was promoted from (`named_memories.copy_source_term`). A computed row, a
    digest and an entity summary read no row, and a conversation chunk and an observation
    are keyed apart from their row (`_KEYED_APART`): they name none, and a page that names
    none sends no statement. A label scope or read scope that cannot be read raises before
    any statement is sent, and a caller names the count it could not read.

    The statement reads the live links at the hits' keys first and judges versions only at
    a key that holds one, so a page whose keys hold no link reads no `loom.memory` row. Its
    rows and bytes still grow with another row's links at a hit's key and with the versions
    at a linked key the caller is not served. Before it is sent, the request's store
    figures are held back by the scope it reads under
    (`request_work.withhold_store_parts_under`): always where its condition reads a label
    column, else where the org may hold a labelled row. It reads as `_counted_reads`
    says."""
    named: list[Any] = []
    copies: set[tuple[str, str]] = set()
    for hit in hits:
        if is_shared_row(hit):
            copies.add(hit_row(hit, input.namespace))
        elif names_memory(hit) and getattr(hit, "source", "") not in _KEYED_APART:
            named.append(hit)
    if not named and not copies:
        return 0
    names = sorted({memory_name(hit, input.namespace) for hit in named})
    stored = sorted({name[0] for name in names} | {ns for ns, _ in copies})
    params: dict[str, Any] = {
        "org": input.org,
        "linked": sorted({linked for name in stored for linked in link_names(name)}),
    }
    in_scope = scope_and(request_scope(), params)
    by_key, by_id, _ = memory_terms(named, input, params)
    if named:
        params["names"] = [list(name) for name in names]
    # Where the links of the memories named by key can be stored: under each name they can
    # be stored in, at the key that ends the name. A cited memory, named (namespace, id),
    # takes its key from its row.
    params["pairs"] = sorted(
        {(linked, name[-1]) for name in names if len(name) > 2 for linked in link_names(name[0])}
    )
    copied = [copy_source_term(sorted(copies), input, params)] if copies else []
    labels = await label_scope.scope(input.org, sorted({target_of(name) for name in stored}))
    sql = fill_terms(_support_sql(by_key, by_id, copied, in_scope), labels, params)
    await request_work.withhold_store_parts_under(input.org, labels)
    from server.observability.otel import traced

    with (
        traced(
            "ch.query.memory_belief_sources",
            op="evidence_support",
            keys=len(names) + len(copies),
        ),
        _counted_reads(params["linked"]),
    ):
        rows = await get_client().query_all(sql, params=params)
    return int(rows[0]["n"]) if rows else 0


async def key_support_count(org: str, namespace: str, memory_key: str, *, ch: _CHClient) -> int:
    """The live belief sources of the live memories at `memory_key` in `namespace` that the
    request is served (`_key_support_sql`), as memory.backlinks counts them: none of
    another row of the key the request's label scope or read scope leaves out, such as a
    row that carries a removal it does not hold, a labelled row or kept version under a set
    it does not read, or a memory whose head a revision under such a set moved to the
    shadow. The read prunes by the names and judges the versions after, so the rows it reads
    grow with a version at the key the request is not served: it holds the request's store
    figures back by its scope (`request_work.scope_and_withhold`). A label scope that
    cannot be read raises before any statement is sent. It reads as `_counted_reads` says."""
    labels = await request_work.scope_and_withhold(org, [namespace])
    names = terms_names(labels)
    params: dict[str, Any] = {
        "org": org,
        "linked": sorted({linked for name in names for linked in link_names(name)}),
    }
    in_scope = scope_and(request_scope(), params)
    sql = fill_terms(_key_support_sql(key_term(memory_key, params), in_scope), labels, params)
    with _counted_reads(params["linked"]):
        rows = await ch.query_all(sql, params=params)
    return int(rows[0]["n"]) if rows else 0
