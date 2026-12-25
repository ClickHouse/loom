"""The statements `facts.list` and `facts.related` read relations with.

`loom.entity_triples` is plain MergeTree: every observation is its own row (`co_occur`
1 an insert; the engine never collapses them), so a relation's total is `sum()` over its
rows at read time, and the interval test applies to the raw rows before the sum:
`valid_from` and `valid_to` vary from row to row.

Under the support test (`supported`, `store.graph_support`) a relation is served only
while a live row's current value states it, tested before the rank. A relation stored
only as facet edges has no row and is served on its interval (`RELATIONS`). Each read
tests a window of its strongest candidates first (`list_statements`,
`related_statements`)."""

from __future__ import annotations

from collections.abc import Sequence

from server.core.ch_params import one_of
from server.memory.store.fact_graph import STRONGEST_PROVENANCE_SQL, tier_rank_sql
from server.memory.store.graph_support import (
    RELATIONS,
    SOURCE_KEYS,
    WINDOW,
    followed_sql,
    support_sql,
)

# The candidates an unfiltered `facts.list` tests before it answers with what it found,
# in multiples of the page.
SCAN = 50  # not a setting: the bound of a read whose exact form reads the namespace's links

_TRIPLE = ("subject", "relation", "object")
_LISTED = (*_TRIPLE, "co_occur", "last_seen", "provenance_tier")
_COUNTS = ("open_rows", "ended_rows")
# What the support test asks of a relation beside its name: whether it is stored only
# as facet edges and, at a past time, how many of its observations in the read's
# interval have no recorded end, and how many have one.
_FACET_ONLY = """,
            countIf(provenance != 'facet') = 0 AS facet_only"""
_INTERVAL_COUNTS = """,
            countIf(valid_to IS NULL) AS open_rows,
            countIf(valid_to IS NOT NULL) AS ended_rows"""
_LIST_ORDER = {
    "co_occur": "co_occur DESC, last_seen DESC",
    "recency": "last_seen DESC, co_occur DESC",
}


def interval_sql(*, past: bool) -> str:
    """A relation's own interval test, on its raw rows: half-open, so a relation whose
    end is the read's second is outside. `past` reads at `{as_of:DateTime}`."""
    if past:
        return (
            "(valid_from IS NULL OR valid_from <= {as_of:DateTime}) "
            "AND (valid_to IS NULL OR valid_to > {as_of:DateTime})"
        )
    return "(valid_to IS NULL OR valid_to > now())"


def _tested(*, past: bool) -> tuple[str, list[str]]:
    """(the columns the support test adds to a read's candidates, their names)."""
    if past:
        return _FACET_ONLY + _INTERVAL_COUNTS, ["facet_only", *_COUNTS]
    return _FACET_ONLY, ["facet_only"]


def list_sql(
    where: Sequence[str],
    *,
    having: str,
    sort_by: str,
    supported: bool = False,
    past: bool = False,
    scan: int = 0,
) -> str:
    """One page of `facts.list`: the relations `where` keeps (predicates over the raw
    rows, the interval test among them), summed, `having` applied to the sums, in the
    order `sort_by` names, at most `{lim:UInt32}`.

    `supported`: only the relations a row stands behind, each with `source_keys`: the
    keys of the rows that hold it now, or with `past` of the rows that stated it.
    Tested before the rank, so the page is exact. `scan`, with `supported`: only the
    first `lim * scan` candidates in rank order are tested. Each row then has `ok`
    (supported) and `short`: more candidates lie past the tested ones and fewer than
    `lim` of those are supported, so the rows are no page. A short read returns its
    first candidate, supported or not, to carry the mark.

    The min-co-occur test is in `having` and names the alias: in WHERE `co_occur` would
    resolve to the aggregate (ILLEGAL_AGGREGATION), and so would a repeated
    `sum(co_occur)`. The tier is not `AS provenance`: with a provenance filter in WHERE
    the analyzer resolves that alias into the aggregate (code 184)."""
    extra, names = _tested(past=past) if supported else ("", [])
    order = _LIST_ORDER[sort_by]
    candidates = f"""
        SELECT
            subject, relation, object,
            sum(co_occur) AS co_occur,
            max(last_seen) AS last_seen,
            -- The strongest tier behind the aggregated triple.
            {STRONGEST_PROVENANCE_SQL} AS provenance_tier{extra}
        FROM loom.entity_triples
        WHERE {" AND ".join(where)}
        GROUP BY subject, relation, object
        {having}"""
    if not supported:
        return f"""{candidates}
        ORDER BY {order}
        LIMIT {{lim:UInt32}}
    """
    # Ties are broken by name, so the window and the page agree on one order.
    order += ", subject, relation, object"
    columns = [*_LISTED, *names]
    keys = "stated_keys" if past else "held_keys"
    followed = followed_sql(past=past, fact=RELATIONS)
    listed = ", ".join(f"t.{column} AS {column}" for column in (*_LISTED, "facet_only"))
    join = f"""LEFT JOIN backed AS b
        ON b.subject = t.subject AND b.relation = t.relation AND b.object = t.object
    ORDER BY {"rn" if scan else order}"""
    if not scan:
        return f"""{support_sql(candidates, columns, fact=RELATIONS, past=past)}
    SELECT {listed}, b.{keys} AS source_keys
    FROM (
        SELECT * FROM reached
        WHERE {followed}
        ORDER BY {order}
        LIMIT {{lim:UInt32}}
    ) AS t
    {join}
    """
    window = f"{{lim:UInt32}} * {scan}"
    reached = f"""
        SELECT {", ".join(columns)}, rn, more
        FROM (
            SELECT *,
                   row_number() OVER (ORDER BY {order}) AS rn,
                   count() OVER () > {window} AS more
            FROM ({candidates}
                ORDER BY {order}
                LIMIT {window} + 1
            )
        )
        WHERE rn <= {window}"""
    return f"""{support_sql(reached, [*columns, "rn", "more"], fact=RELATIONS, past=past)}
    SELECT {listed}, b.{keys} AS source_keys, t.ok AS ok, t.short AS short, t.rn AS rn
    FROM (
        SELECT * FROM (
            SELECT *,
                   countIf(ok) OVER () AS held_rows,
                   more AND held_rows < {{lim:UInt32}} AS short
            FROM (SELECT *, {followed} AS ok FROM reached)
        )
        WHERE ok OR (short AND rn = 1)
        ORDER BY rn
        LIMIT {{lim:UInt32}}
    ) AS t
    {join}
    """


def list_statements(
    where: Sequence[str], *, having: str, sort_by: str, past: bool, named: bool
) -> tuple[str, str]:
    """(the first read, the read made when the first is short) of a `facts.list` under
    the support test. The first tests the candidates of `WINDOW` pages. For a read
    `named` by a subject, an object, an entity or a relation the second tests every
    candidate and is exact; for a read of the whole namespace it tests `SCAN` pages,
    and a second read still short is a truncated answer."""

    def page(scan: int) -> str:
        return list_sql(where, having=having, sort_by=sort_by, supported=True, past=past, scan=scan)

    return page(WINDOW), page(0 if named else SCAN)


# The predicates of each end a `facts.list` binds, on the forward half of an oriented page
# and on its backward half, which reads its stored rows with their ends swapped.
_HALF_ENDS = {
    "subj": ("subject IN {subj:Array(String)}", "object IN {subj:Array(String)}"),
    "obj": ("object IN {obj:Array(String)}", "subject IN {obj:Array(String)}"),
    "ent": ("(subject IN {ent:Array(String)} OR object IN {ent:Array(String)})",) * 2,
}
# The order of an oriented page's window: the served rows by their sums before the support
# test (`total`, `latest`), as `_LIST_ORDER` orders a page.
_ORIENTED_RANK = {
    "co_occur": "total DESC, latest DESC, d_subject, d_object",
    "recency": "latest DESC, total DESC, d_subject, d_object",
}
# The sum a window's served row is ranked by before the support test, and after it.
_ORIENTED_BOUND = {"co_occur": ("total", "total_co_occur"), "recency": ("latest", "latest_seen")}


def _oriented_halves(
    where: Sequence[str],
    ends: Sequence[str],
    *,
    backward: bool,
    symmetric: bool,
    extra: str,
    typed: Sequence[tuple[str, str]] = (),
) -> str:
    """The stored rows of an oriented page: the forms `{fwd:Array(String)}` with the ends
    `ends` names as stated, and with `backward` the forms `{bwd:Array(String)}` with those
    ends swapped, marked `swapped`. `typed` holds an unanchored type set's test of each
    half, (forward, backward): the set is bound on the end it is served on. `symmetric`:
    both halves read the forms of a verb that is its own inverse, so the second leaves out
    the rows the first reads. Each half is `list_sql`'s candidates."""

    def reads(forms: str, swapped: int) -> list[str]:
        """The tests, beyond `where`, of the rows the half over `forms` reads."""
        return [
            f"relation IN {{{forms}:Array(String)}}",
            *(_HALF_ENDS[e][swapped] for e in ends),
            *(pair[swapped] for pair in typed),
        ]

    def half(forms: str, swapped: int) -> str:
        tests = [*where, *reads(forms, swapped)]
        if swapped and symmetric:
            # A row both halves read (`cy married_to cy` from `cy`) is one stored row, served
            # once, as stated. Other verbs' halves share no form, so no row is read twice.
            tests.append(f"NOT ({' AND '.join(reads('fwd', 0))})")
        return f"""
            SELECT subject, relation, object,
                   sum(co_occur) AS co_occur,
                   max(last_seen) AS last_seen,
                   {STRONGEST_PROVENANCE_SQL} AS provenance_tier{extra},
                   {swapped} AS swapped
            FROM loom.entity_triples
            WHERE {" AND ".join(tests)}
            GROUP BY subject, relation, object"""

    return half("fwd", 0) + (
        f"""
            UNION ALL{half("bwd", 1)}"""
        if backward
        else ""
    )


def oriented_list_sql(
    where: Sequence[str],
    *,
    ends: Sequence[str],
    backward: bool,
    symmetric: bool,
    min_co: bool,
    sort_by: str,
    supported: bool = False,
    past: bool = False,
    scan: int = 0,
    typed: Sequence[tuple[str, str]] = (),
) -> str:
    """One page of a `facts.list` over a registered relation: the stored rows of its
    halves (`_oriented_halves`; `where` holds the predicates both share, `ends` the names
    of the ends bound, `symmetric` says both halves read one verb's forms), each served in
    the orientation asked and merged per served `(subject, object)`: `co_occur` summed,
    the latest `last_seen` and the strongest tier, `via_inverse` when a swapped row is
    among them, the forms behind it in `stored_relations`, under the relation
    `{shown:String}`. `min_co` tests the merged sum against `{min_co:UInt32}`. At most
    `{lim:UInt32}` rows, in the order `sort_by` names. `typed` holds the per-half tests of
    an unanchored type set (`_oriented_halves`).

    `supported`, `past` and `scan` read as `list_sql` reads them. Under the support test
    each stored row is tested and a served row sums the rows that pass, so `source_keys`,
    `facet_only` (every row passing is stored only as facet edges) and the sums are those
    of its supported rows. With `scan` the window is the first `lim * scan` served rows by
    their sums before the test, and a row keeps its place before every row past it when
    the test left its sums whole or what passed still ranks above the first one past it;
    the rows are `short` when fewer than `lim` keep their place.

    The test reads the stored columns: a served value is named so no column of
    `loom.entity_triples` is shadowed, and takes the column's name only in the outermost
    SELECT, which aggregates nothing."""
    extra, names = _tested(past=past) if supported else ("", [])
    halves = _oriented_halves(
        where, ends, backward=backward, symmetric=symmetric, extra=extra, typed=typed
    )
    order = f"{_LIST_ORDER[sort_by]}, subject, object"
    served = """d_subject AS subject, {shown:String} AS relation, d_object AS object,
           total_co_occur AS co_occur, latest_seen AS last_seen, tier AS provenance_tier,
           via AS via_inverse, stored_forms AS stored_relations"""
    displayed = """if({o}swapped = 1, {o}object, {o}subject) AS d_subject,
                   if({o}swapped = 1, {o}subject, {o}object) AS d_object"""
    having = "\n            HAVING total_co_occur >= {min_co:UInt32}" if min_co else ""
    if not supported:
        return f"""
    SELECT {served}
    FROM (
        SELECT {displayed.format(o="")},
               sum(co_occur) AS total_co_occur,
               max(last_seen) AS latest_seen,
               argMin(provenance_tier, {tier_rank_sql("provenance_tier")}) AS tier,
               max(swapped) AS via,
               arraySort(groupUniqArray(relation)) AS stored_forms
        FROM ({halves}
        )
        GROUP BY d_subject, d_object{having}
    )
    ORDER BY {order}
    LIMIT {{lim:UInt32}}
    """
    columns = [*_LISTED, *names, "swapped"]
    keys = "stated_keys" if past else "held_keys"
    followed = followed_sql(past=past, fact=RELATIONS)
    tested = f"""FROM (SELECT *, {followed} AS ok FROM reached) AS o
        LEFT JOIN backed AS b
            ON b.subject = o.subject AND b.relation = o.relation AND b.object = o.object"""
    if not scan:
        return f"""{support_sql(halves, columns, fact=RELATIONS, past=past)}
    SELECT {served}, key_list AS source_keys, all_facet AS facet_only
    FROM (
        SELECT {displayed.format(o="o.")},
               sum(o.co_occur) AS total_co_occur,
               max(o.last_seen) AS latest_seen,
               argMin(o.provenance_tier, {tier_rank_sql("o.provenance_tier")}) AS tier,
               max(o.swapped) AS via,
               arraySort(groupUniqArray(o.relation)) AS stored_forms,
               arraySlice(arrayDistinct(arrayFlatten(groupArray(b.{keys}))), 1, {SOURCE_KEYS})
                   AS key_list,
               min(o.facet_only) AS all_facet
        {tested}
        WHERE o.ok
        GROUP BY d_subject, d_object{having}
    )
    ORDER BY {order}
    LIMIT {{lim:UInt32}}
    """
    window = f"{{lim:UInt32}} * {scan}"
    ranked_by, sum_after = _ORIENTED_BOUND[sort_by]
    ranked = ["d_subject", "d_object", "total", "latest", "rn", "bound", "more"]
    min_total = "\n                WHERE total >= {min_co:UInt32}" if min_co else ""
    reached = f"""
        SELECT {", ".join([*columns, *ranked])}
        FROM (
            SELECT *,
                   max(rn) OVER () > {window} AS more,
                   maxIf({ranked_by}, rn = {window} + 1) OVER () AS bound
            FROM (
                SELECT *, dense_rank() OVER (ORDER BY {_ORIENTED_RANK[sort_by]}) AS rn
                FROM (
                    SELECT *,
                           sum(co_occur) OVER (PARTITION BY d_subject, d_object) AS total,
                           max(last_seen) OVER (PARTITION BY d_subject, d_object) AS latest
                    FROM (
                        SELECT *, {displayed.format(o="")}
                        FROM ({halves}
                        )
                    )
                ){min_total}
            )
        )
        WHERE rn <= {window}"""
    kept = "countIf(o.ok) > 0" + (" AND total_co_occur >= {min_co:UInt32}" if min_co else "")
    whole = "total_co_occur = total AND latest_seen = latest"
    return f"""{support_sql(reached, [*columns, *ranked], fact=RELATIONS, past=past)}
    SELECT {served}, key_list AS source_keys, all_facet AS facet_only, kept AS ok,
           cut AS short
    FROM (
        SELECT *,
               countIf(kept AND ({sum_after} > bound OR {whole})) OVER () AS placed,
               more AND placed < {{lim:UInt32}} AS cut
        FROM (
            SELECT {", ".join(f"o.{column} AS {column}" for column in ranked)},
                   sumIf(o.co_occur, o.ok) AS total_co_occur,
                   maxIf(o.last_seen, o.ok) AS latest_seen,
                   argMinIf(o.provenance_tier, {tier_rank_sql("o.provenance_tier")}, o.ok)
                       AS tier,
                   maxIf(o.swapped, o.ok) AS via,
                   arraySort(groupUniqArrayIf(o.relation, o.ok)) AS stored_forms,
                   arraySlice(
                       arrayDistinct(arrayFlatten(groupArrayIf(b.{keys}, o.ok))), 1, {SOURCE_KEYS}
                   ) AS key_list,
                   minIf(o.facet_only, o.ok) AS all_facet,
                   {kept} AS kept
            {tested}
            GROUP BY {", ".join(f"o.{column}" for column in ranked)}
        )
    )
    WHERE kept OR (cut AND rn = 1)
    ORDER BY {order}
    LIMIT {{lim:UInt32}}
    """


def oriented_statements(
    where: Sequence[str],
    *,
    ends: Sequence[str],
    backward: bool,
    symmetric: bool,
    min_co: bool,
    sort_by: str,
    past: bool,
    typed: Sequence[tuple[str, str]] = (),
) -> tuple[str, str]:
    """(the first read, the read made when the first is short) of an oriented page under
    the support test: the first tests the stored rows of the first `WINDOW` pages of served
    rows, the second every stored row, and is exact (a relation names the read)."""

    def page(scan: int) -> str:
        return oriented_list_sql(
            where,
            ends=ends,
            backward=backward,
            symmetric=symmetric,
            min_co=min_co,
            sort_by=sort_by,
            supported=True,
            past=past,
            scan=scan,
            typed=typed,
        )

    return page(WINDOW), page(0)


def _role_sql(passing: str = "") -> str:
    """A neighbour's `role`, aggregated over the `side` of each of its relations: that
    side, or `both` when they are on both sides of the entity. `passing` names a column
    that marks the relations to count; a neighbour with none of them has the role ''."""
    if passing:
        least, most = f"minIf(side, {passing})", f"maxIf(side, {passing})"
    else:
        least, most = "min(side)", "max(side)"
    return f"if({least} = {most}, {least}, 'both')"


def _sides(inverse: str) -> tuple[str, str]:
    """(the neighbour's side where the entity is a relation's subject, where it is its
    object). `inverse` is a test of a relation stored under an inverse: such a relation
    reads the other way round, so its neighbour takes the other side."""
    if not inverse:
        return "'object'", "'subject'"
    return f"if({inverse}, 'subject', 'object')", f"if({inverse}, 'object', 'subject')"


def related_sql(*, supported: bool = False, past: bool = False, inverse: str = "") -> str:
    """The neighbours of the entity spelled `{ent:Array(String)}` over any relation,
    one row a neighbour, strongest first and equal sums in name order, at most
    `{lim:UInt32}`. `co_occur` is the sum over both sides of the entity's relations,
    summed before the cut. `role` is the neighbour's side: `object` where the entity
    is the subject, `subject` where it is the object, `both` for a neighbour on both
    sides. `supported`: over the relations a row stands behind only, tested before the
    sum, so a neighbour only a deleted row related is not returned. `inverse`, a test of
    a relation stored under its verb's inverse (`_sides`): such a relation counts on the
    other side.

    The halves name a relation's side `side` and its sum `weight`, so the output's
    `role` and `co_occur` name the aggregates alone and no column under them."""
    interval = interval_sql(past=past)
    as_subject, as_object = _sides(inverse)
    if not supported:
        # A side read from the relation groups by it too.
        by_side = ", side" if inverse else ""
        halves = f"""
            SELECT object AS neighbor, {as_subject} AS side, sum(co_occur) AS weight
            FROM loom.entity_triples
            WHERE org = {{org:String}}
              AND namespace = {{ns:String}}
              AND subject IN {{ent:Array(String)}}
              AND {interval}
            GROUP BY object{by_side}
            UNION ALL
            SELECT subject AS neighbor, {as_object} AS side, sum(co_occur) AS weight
            FROM loom.entity_triples
            WHERE org = {{org:String}}
              AND namespace = {{ns:String}}
              AND object IN {{ent:Array(String)}}
              AND {interval}
            GROUP BY subject{by_side}"""
        reached = ""
    else:
        extra, names = _tested(past=past)
        followed = followed_sql(past=past, fact=RELATIONS)
        # One row a relation the entity is an end of; `weight` is not `co_occur`, which
        # would resolve to the aggregate inside its own sum.
        reached = support_sql(
            f"""
        SELECT subject, relation, object, sum(co_occur) AS weight{extra}
        FROM loom.entity_triples
        WHERE org = {{org:String}}
          AND namespace = {{ns:String}}
          AND (subject IN {{ent:Array(String)}} OR object IN {{ent:Array(String)}})
          AND {interval}
        GROUP BY subject, relation, object""",
            [*_TRIPLE, "weight", *names],
            fact=RELATIONS,
            past=past,
        )
        halves = f"""
            SELECT object AS neighbor, {as_subject} AS side, weight
            FROM reached
            WHERE subject IN {{ent:Array(String)}} AND {followed}
            UNION ALL
            SELECT subject AS neighbor, {as_object} AS side, weight
            FROM reached
            WHERE object IN {{ent:Array(String)}} AND {followed}"""
    return f"""{reached}
        SELECT neighbor, {_role_sql()} AS role, sum(weight) AS co_occur
        FROM ({halves}
        )
        WHERE neighbor NOT IN {{ent:Array(String)}}
        GROUP BY neighbor
        ORDER BY co_occur DESC, neighbor
        LIMIT {{lim:UInt32}}
    """


def related_window_sql(*, past: bool = False, inverse: str = "") -> str:
    """`related_sql` under the support test, over the relations the read can keep, a
    relation `inverse` holds on the other side as there. The
    neighbours are ranked by the summed `co_occur` of every relation in the interval,
    both sides of the entity together, and only the relations of the first
    `lim * WINDOW` neighbours are tested, so the links and rows read do not grow with
    the entity's relations. A neighbour's `co_occur` and `role` are those of its
    relations that pass.

    A neighbour past the window has at most the sum it is ranked by. So a neighbour of
    the window keeps its place before all of them when every relation of it is
    supported, or when what is supported outweighs the first neighbour past the window
    (`bound`). The rows are `short` when neighbours lie past the window and fewer than
    `lim` of the window keep their place: one past it could then be among the first
    `lim`. A short read returns its first neighbour, supported or not, to carry the
    mark; with no relation that passes its `role` is ''."""
    ent = "{ent:Array(String)}"
    extra, names = _tested(past=past)
    window = f"{{lim:UInt32}} * {WINDOW}"
    # The entity as subject puts its neighbour on the object side, unless the relation is
    # stored under an inverse.
    entity_subject = f"(subject IN {ent}) != ({inverse})" if inverse else f"subject IN {ent}"
    ranked = ["neighbor", "total", "rn", "bound", "more"]
    columns = [*_TRIPLE, "weight", *names, "side", *ranked]
    reached = f"""
        SELECT {", ".join(columns)}
        FROM (
            SELECT *,
                   max(rn) OVER () > {window} AS more,
                   maxIf(total, rn = {window} + 1) OVER () AS bound
            FROM (
                SELECT *, dense_rank() OVER (ORDER BY total DESC, neighbor) AS rn
                FROM (
                    SELECT *, sum(weight) OVER (PARTITION BY neighbor) AS total
                    FROM (
                        SELECT subject, relation, object, sum(co_occur) AS weight{extra},
                               if(subject IN {ent}, object, subject) AS neighbor,
                               if({entity_subject}, 'object', 'subject') AS side
                        FROM loom.entity_triples
                        WHERE org = {{org:String}}
                          AND namespace = {{ns:String}}
                          AND (subject IN {ent} OR object IN {ent})
                          AND NOT (subject IN {ent} AND object IN {ent})
                          AND {interval_sql(past=past)}
                        GROUP BY subject, relation, object
                    )
                )
            )
        )
        WHERE rn <= {window}"""
    return f"""{support_sql(reached, columns, fact=RELATIONS, past=past)}
        SELECT neighbor, role, co_occur, short
        FROM (
            SELECT *,
                   countIf(held > 0 AND (co_occur > bound OR co_occur = total)) OVER ()
                       AS placed,
                   more AND placed < {{lim:UInt32}} AS short
            FROM (
                SELECT {", ".join(ranked)}, {_role_sql("ok")} AS role,
                       sumIf(weight, ok) AS co_occur, countIf(ok) AS held
                FROM (SELECT *, {followed_sql(past=past, fact=RELATIONS)} AS ok FROM reached)
                GROUP BY {", ".join(ranked)}
            )
        )
        WHERE held > 0 OR (short AND rn = 1)
        ORDER BY co_occur DESC, neighbor
        LIMIT {{lim:UInt32}}
    """


def related_statements(*, past: bool, inverse: str = "") -> tuple[str, str]:
    """(the first read, the read made when the first is short) of a `facts.related`
    under the support test, each one row a neighbour: the first tests the relations of
    the strongest `WINDOW` pages of neighbours, the second every relation of the
    entity, and is exact. `inverse` as `related_sql` reads it."""
    return (
        related_window_sql(past=past, inverse=inverse),
        related_sql(supported=True, past=past, inverse=inverse),
    )


def key_sources_sql(
    subjects: Sequence[str], relations: Sequence[str], objects: Sequence[str]
) -> tuple[str, dict[str, list[str]]]:
    """(the read, its list parameters) of the keys that name each stored triple whose
    subject, relation and object are among those given (`loom.entity_triple_memories`), at
    most `SOURCE_KEYS` a triple: the sources of a relation no row link is read for. Each
    list is bound in as many parameters as it needs (`ch_params.one_of`), as the ends of a
    full page at the entity name cap outgrow one form field. Read with FINAL: without it
    the read's bytes fall but its wall time rises and the keys served at the cap change
    from call to call."""
    terms: list[str] = []
    params: dict[str, list[str]] = {}
    for column, values in (("subject", subjects), ("relation", relations), ("object", objects)):
        term, bound = one_of(column, values, f"{column}s")
        terms.append(term)
        params |= bound
    sql = f"""
        SELECT subject, relation, object,
               groupArray({SOURCE_KEYS})(memory_key) AS source_keys
        FROM loom.entity_triple_memories FINAL
        WHERE org = {{org:String}}
          AND namespace = {{ns:String}}
          AND {" AND ".join(terms)}
        GROUP BY subject, relation, object
        """
    return sql, params


# The statuses of the rows under each source key, a deleted row as `deleted`.
SOURCE_STATUSES_SQL = """
        SELECT memory_key,
               groupUniqArray(if(tombstoned_at IS NOT NULL, 'deleted', status)) AS statuses
        FROM loom.memory_embeddings FINAL
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND memory_key IN {keys:Array(String)}
        GROUP BY memory_key
        """
