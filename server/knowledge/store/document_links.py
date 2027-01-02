"""`loom.document_links`: one row per version of an edge from a declaring document to a
target address. Reverse reads take candidate keys from `loom.document_link_targets`,
which only the materialized view writes, and decide on this table's newest versions.

`mark_writes.write_wave` is the one caller of `insert`, so every edge version lands in a
wave under its document's claim. The erasure statements live in
`server/erasure/store/steps_living_documents.py`.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence, Sized
from datetime import datetime
from typing import Any, TypedDict, cast

from server.core import ch_params, ch_writes, label_scope, request_work
from server.core.datetimes import naive_utc_now_ms
from server.core.key_range import after_key_params, after_key_sql, key_range_where
from server.core.naming import shadow_name_sql
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain import document_links as rules
from server.knowledge.domain.decision_links import DECISIONS_MAX
from server.knowledge.domain.document_links import EdgeFacts, Kind
from server.knowledge.store.documents import version_past
from server.settings.catalog import DERIVED_FROM_CEILING, REPLACES_CEILING

TABLE = "loom.document_links"
TARGETS_TABLE = "loom.document_link_targets"
KEY = ("namespace", "source_uri", "kind", "edge_id")  # the sort key after its org
COLUMNS = (
    "org",
    "namespace",
    "source_uri",
    "kind",
    "edge_id",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "declared_by",
    "target_namespace",
    "target_uri",
    "target_key",
    "target_user_id",
    "target_revision",
    "target_sha256",
    "state",
    "target_revision_now",
    "checked_at",
    "tombstoned_at",
    "version",
)
_DERIVED_FROM: tuple[Kind, ...] = ("derived_from",)
BOTH_KINDS: tuple[Kind, ...] = ("derived_from", "replaces")  # the edges between documents
RESTS_ON: tuple[Kind, ...] = ("rests_on",)
# not a setting: the most derived_from, replaces and rests_on edges a document can hold,
# from the ceilings of their settings, so a lowered setting never cuts the read of edges
# stored under a higher one. Replaces counts twice: the field and the frontmatter each
# name up to the setting, and the document holds both, by address (`plan_replaces`).
EDGES_PER_DOCUMENT = DERIVED_FROM_CEILING + 2 * REPLACES_CEILING + DECISIONS_MAX
NAMING_MAX = 10_000  # not a setting: the edges naming some documents one read takes
_HISTORY_MAX = 10_000  # not a setting: every version of one document's edges
# the reverse table's sort key after its org, typed as its columns so a keyed read matches
_KEY_TUPLE = (
    "Tuple(String, UInt64, Enum8('derived_from' = 1, 'replaces' = 2, 'rests_on' = 3),"
    " String, String, UUID)"
)

EdgeKey = tuple[str, str, str, str]  # (namespace, source_uri, kind, edge_id)


class LinkRow(TypedDict):
    """One row, every column."""

    org: str
    namespace: str
    source_uri: str
    kind: str
    edge_id: str
    agent: str
    user_id: str
    session_id: str
    actor: str
    declared_by: str
    target_namespace: str
    target_uri: str
    target_key: int
    target_user_id: str
    target_revision: int
    target_sha256: str
    state: str
    target_revision_now: int
    checked_at: datetime
    tombstoned_at: datetime | None
    version: int


def _row(r: dict[str, Any]) -> LinkRow:
    """A row as read: the UUID as text."""
    return cast(LinkRow, {**r, "edge_id": str(r["edge_id"])})


def facts(row: LinkRow) -> EdgeFacts:
    return EdgeFacts(
        edge_id=row["edge_id"],
        kind=cast(Kind, row["kind"]),
        target_namespace=row["target_namespace"],
        target_uri=row["target_uri"],
        target_key=int(row["target_key"]),
        target_revision=int(row["target_revision"]),
        target_sha256=row["target_sha256"],
        target_user_id=row["target_user_id"],
        state=cast(rules.EdgeState, row["state"]),
        target_revision_now=int(row["target_revision_now"]),
        declared_by=cast(rules.DeclaredBy, row["declared_by"]),
        row_version=int(row["version"]),
    )


def edge_key(row: LinkRow) -> EdgeKey:
    return (row["namespace"], row["source_uri"], row["kind"], row["edge_id"])


def link_row(prior: LinkRow | None = None, /, **fields: Any) -> LinkRow:
    """A new version: every column of `prior` (or the defaults of a new edge), `fields`
    over them, checked now (unless `fields` set `checked_at`) and versioned past
    `prior`'s version."""
    base: dict[str, Any] = (
        dict(prior)
        if prior is not None
        else {
            "agent": "-",
            "user_id": "-",
            "session_id": "-",
            "actor": "",
            "declared_by": "field",
            "target_namespace": "",
            "target_uri": "",
            "target_key": 0,
            "target_user_id": "",
            "target_revision": 0,
            "target_sha256": "",
            "state": "live",
            "target_revision_now": 0,
            "tombstoned_at": None,
        }
    )
    at = naive_utc_now_ms()
    out = {**base, "checked_at": at, **fields}
    out["version"] = version_past(int(prior["version"]) if prior is not None else 0)
    missing = set(COLUMNS) - set(out)
    assert not missing, missing
    return cast(LinkRow, {c: out[c] for c in COLUMNS})


async def of_documents(
    org: str,
    docs: Sequence[tuple[str, str]],
    *,
    kinds: Collection[Kind] = _DERIVED_FROM,
    include_ended: bool = False,
    ch: _CHClient | None = None,
) -> list[LinkRow]:
    """S1: the edges `docs` declare (their live ones, or every version's newest with
    `include_ended`): point ranges of the sort key's prefix."""
    wanted = sorted(set(docs))
    live = "" if include_ended else " AND tombstoned_at IS NULL"
    out: list[LinkRow] = []
    for part in ch_params.chunks(wanted):
        n = _HISTORY_MAX if include_ended else EDGES_PER_DOCUMENT * len(part)
        rows = await (ch or _default_client()).query_all(
            f"SELECT * FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND (namespace, source_uri) IN {docs:Array(Tuple(String, String))}"
            f" AND kind IN {{kinds:Array(String)}}{live} LIMIT {{n:UInt32}}",
            {"org": org, "docs": part, "kinds": sorted(kinds), "n": n},
        )
        out += [_row(r) for r in rows]
    return out


async def naming(
    org: str,
    targets: Sequence[tuple[str, str]],
    *,
    kind: Kind,
    limit: int | None,
    include_ended: bool = False,
    declared_under: Sequence[label_scope.LabelScope] | None = None,
    ch: _CHClient | None = None,
) -> list[LinkRow]:
    """S2: the live edges of `kind` whose newest version names one of `targets` (or every
    such edge with `include_ended`: a history names ended ones), at most `limit` however
    many statements the list takes, every one with None (the decision-link planner, which
    must reach each document resting on a key it plans; the reverse table's point ranges
    bound the read): keys from those point ranges, decided on this table's newest
    versions, the exact address matched (a key collision names nothing). With
    `declared_under`, only the edges whose declaring document, read at the addresses of
    those ranges and judged on its newest version, one of those scopes admits: an edge
    they leave out takes no place of `limit`."""
    wanted = [(t, (t[0], rules.target_key(org, *t))) for t in sorted(set(targets))]
    live = "" if include_ended else " AND tombstoned_at IS NULL"
    ranges = _ranges(live)
    bound: dict[str, Any] = {}
    declared = ""
    if declared_under is not None:
        admitted = " OR ".join(
            label_scope.namespaces_sql(scope, bound, prefix=f"dc{i}")
            for i, scope in enumerate(declared_under)
        )
        declared = f"""AND (namespace, source_uri) IN (
                  SELECT namespace, source_uri FROM loom.documents FINAL
                  WHERE org = {{org:String}}
                    AND (namespace, source_uri) IN (SELECT namespace, source_uri {ranges})
                    AND ({admitted or "0"}))"""
    cap = "" if limit is None else "LIMIT {limit:UInt32}"
    out: list[LinkRow] = []
    for part in ch_params.chunks_multi(wanted, widths=_naming_widths):
        left = {} if limit is None else {"limit": limit - len(out)}
        rows = await (ch or _default_client()).query_all(
            f"""
            SELECT * FROM {TABLE} FINAL
            WHERE org = {{org:String}} AND kind = {{kind:String}}
              AND (org, namespace, source_uri, kind, edge_id) IN (
                  SELECT org, namespace, source_uri, kind, edge_id {ranges})
              AND (target_namespace, target_uri) IN {{targets:Array(Tuple(String, String))}}{live}
              {declared}
            {cap}
            """,
            {
                "org": org,
                "kind": kind,
                "keys": [k for _, k in part],
                "targets": [t for t, _ in part],
            }
            | bound
            | left,
        )
        out += [_row(r) for r in rows]
        if limit is not None and len(out) >= limit:
            break
    return out


def _naming_widths(pair: tuple[tuple[str, str], tuple[str, int]]) -> tuple[int, int]:
    """What a target adds to `naming`'s two list parameters: its key, then its address."""
    target, key = pair
    return ch_params.rendered_width(key), ch_params.rendered_width(target)


def _ranges(live: str) -> str:
    """S2's point ranges: the reverse table's rows of the statement's `kind` at the keys
    of `keys`, those of live edges unless `live` is empty."""
    return f"""FROM {TARGETS_TABLE}
                  WHERE org = {{org:String}}
                    AND (target_namespace, target_key) IN {{keys:Array(Tuple(String, UInt64))}}
                    AND kind = {{kind:String}}{live}"""


async def declaring_namespaces(
    org: str, targets: Sequence[tuple[str, str]], *, kind: Kind, ch: _CHClient | None = None
) -> set[str]:
    """S2's point ranges: the namespaces of the documents that declare a live edge of
    `kind` naming one of `targets`, read from the reverse table's rows alone, so they may
    hold one whose edge has since ended or names another target with the same key. Each
    statement, one per chunk of `targets`, keeps the first `NAMING_MAX` by name: a
    namespace past them is not returned, so a caller that judges the declaring documents
    by the namespaces returned (`link_targets.replacing`) counts that namespace's as
    hidden, with no mark on its answer."""
    keys = sorted({(t[0], rules.target_key(org, *t)) for t in targets})
    out: set[str] = set()
    for part in ch_params.chunks(keys):
        rows = await (ch or _default_client()).query_all(
            f"""
            SELECT DISTINCT namespace {_ranges(" AND tombstoned_at IS NULL")}
            ORDER BY namespace
            LIMIT {{limit:UInt32}}
            """,
            {"org": org, "kind": kind, "keys": part, "limit": NAMING_MAX},
        )
        out |= {r["namespace"] for r in rows}
    return out


# An edge's key in the reverse table past its target and kind: (namespace, source_uri,
# edge id as text), the order a reverse read takes them in.
Declaring = tuple[str, str, str]
_DECLARING = ("namespace", "source_uri", "edge_id")


def _in_order(keys: Sized) -> str:
    """The settings of a reverse read of `keys`, its target keys: `REVERSE_IN_ORDER` for
    one, none for several. A read of several here limits each key apart (`reverse_keys`)
    or sorts their rows by document (`resting_pages`), so it reads every row of each past
    its cursor however it runs."""
    return rules.REVERSE_IN_ORDER if len(keys) == 1 else ""


async def reverse_keys(
    org: str,
    targets: Sequence[tuple[str, str]],
    *,
    kind: Kind,
    per_target: int,
    after: Declaring | None = None,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], list[Declaring]]:
    """Of each of `targets`, the first `per_target` keys of `kind` the reverse table files
    under its target key, in key order, and with `after` only those past it, compared
    column by column so the primary index reads only the range past it: decided on the
    reverse table's own newest versions, live ones. A key whose edge `loom.document_links`
    no longer holds, or whose edge names another address (scrubbed, or a key collision),
    is taken all the same: a read decides from these keys whether a target has keys left
    and where the next read starts, so it moves past them, and `edges_at` reads which of
    them are the target's live edges. Two addresses with one target key take the same
    keys. A read of one target key reads the keys it takes and up to three granules of
    each part around them (`REVERSE_IN_ORDER`), so a target's reads on read its keys
    once, plus up to three granules of each part per read; a read of several reads
    through each one's keys, as LIMIT BY skips none."""
    named: dict[tuple[str, int], list[tuple[str, str]]] = {}
    for t in sorted(set(targets)):
        named.setdefault((t[0], rules.target_key(org, *t)), []).append(t)
    params: dict[str, Any] = {"org": org, "kind": kind, "each": per_target}
    past = ""
    if after is not None:
        past = " AND " + after_key_sql(_DECLARING, ("String", "String", "UUID"))
        params |= after_key_params(after)
    out: dict[tuple[str, str], list[Declaring]] = {t: [] for ts in named.values() for t in ts}
    for part in ch_params.chunks(list(named)):
        rows = await (ch or _default_client()).query_all(
            f"""
            SELECT target_namespace, target_key, namespace, source_uri, edge_id
            FROM {TARGETS_TABLE} FINAL
            WHERE org = {{org:String}}
              AND (target_namespace, target_key) IN {{keys:Array(Tuple(String, UInt64))}}
              AND kind = {{kind:String}} AND tombstoned_at IS NULL{past}
            ORDER BY target_namespace, target_key, kind, namespace, source_uri, edge_id
            LIMIT {{each:UInt32}} BY target_namespace, target_key
            LIMIT {{n:UInt32}}{_in_order(part)}
            """,
            params | {"keys": part, "n": per_target * len(part)},
        )
        for r in rows:
            key = (str(r["target_namespace"]), int(r["target_key"]))
            for t in named[key]:
                out[t].append((str(r["namespace"]), str(r["source_uri"]), str(r["edge_id"])))
    return out


async def edges_at(
    org: str,
    keys: Mapping[tuple[str, str], Sequence[Declaring]],
    *,
    kind: Kind,
    ch: _CHClient | None = None,
) -> list[LinkRow]:
    """The live edges of `kind` at the keys `reverse_keys` took for each target whose newest
    version names that target, by its exact address: a key whose edge is gone, ended or
    names another address gives none. One statement however many keys, bound as one table
    (`ch_params.bound_rows`)."""
    wanted = {(t, k) for t, ks in keys.items() for k in ks}
    at = sorted({k for _, k in wanted})
    if not at:
        return []
    params: dict[str, Any] = {"org": org, "kind": kind, "n": len(at)}
    table = ch_params.bound_rows(params, "at", _DECLARING, ("String", "String", "UUID"), at)
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT * FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND kind = {{kind:String}}
          AND (namespace, source_uri, edge_id) IN ({table})
          AND tombstoned_at IS NULL
        LIMIT {{n:UInt32}}
        """,
        params,
    )
    return [
        e
        for e in map(_row, rows)
        if (
            (e["target_namespace"], e["target_uri"]),
            (e["namespace"], e["source_uri"], e["edge_id"]),
        )
        in wanted
    ]


# S5's edges: the live replaces edges naming a document of the names a list reads, from
# the reverse table's (org, target_namespace) range.
_REPLACED_RANGE = f"""
    FROM {TARGETS_TABLE}
    WHERE org = {{replaced_org:String}} AND target_namespace IN {{replaced_ns:Array(String)}}
      AND kind = 'replaces' AND tombstoned_at IS NULL"""
# A declaring document outside the names a list's scope judges that no label hides from a
# reader of its namespace: a plain document that carries no removal entry. A shadow's
# document, or one that carries a removal, the list's scope cannot judge.
_PLAIN_ELSEWHERE = (
    "(NOT has({replaced_targets:Array(String)}, namespace)"
    f" AND NOT {shadow_name_sql()} AND empty(reach_removed))"
)


def replaced_targets_sql(params: dict[str, Any], org: str, scope: label_scope.LabelScope) -> str:
    """S5: ' AND …' keeping the documents of `org` under the names `scope` reads (its
    targets and their readable shadows, `label_scope.read_names`) that no live replaces
    edge names by the name they are stored under, as `naming` matches a replacer. Only an
    edge whose declaring document no label hides from the caller counts: one `scope`'s
    condition admits, or one of another namespace that `_PLAIN_ELSEWHERE` keeps, which
    counts whatever the caller's grant there, as a get names such a replacer
    `readable: false`. Keys come from the reverse table's (org, target_namespace) range,
    decided on this table's newest versions; the declaring documents are read at the
    addresses of that range. The replacer's liveness is not joined (a live edge implies a
    live replacer). It binds the org and names it reads, so it needs no parameter of the
    statement it is nested in."""
    params["replaced_org"], params["replaced_ns"] = org, label_scope.read_names(scope)
    params["replaced_targets"] = list(scope.targets or ())
    admitted = label_scope.namespaces_sql(scope, params, prefix="rp")
    return f"""
    AND (namespace, source_uri) NOT IN (
        SELECT target_namespace, target_uri FROM {TABLE} FINAL
        WHERE org = {{replaced_org:String}} AND kind = 'replaces'
          AND target_namespace IN {{replaced_ns:Array(String)}} AND tombstoned_at IS NULL
          AND (org, namespace, source_uri, kind, edge_id) IN (
              SELECT org, namespace, source_uri, kind, edge_id {_REPLACED_RANGE})
          AND (namespace, source_uri) IN (
              SELECT namespace, source_uri FROM loom.documents FINAL
              WHERE org = {{replaced_org:String}}
                AND (namespace, source_uri) IN (SELECT namespace, source_uri {_REPLACED_RANGE})
                AND ({admitted} OR {_PLAIN_ELSEWHERE})))"""


def resting_term(org: str, namespace: str, key: str) -> Callable[[dict[str, Any]], str]:
    """A term over `namespace` and `source_uri` keeping the documents with a live
    rests_on edge to the decision `key` of `namespace`: a prefix read of the reverse
    table, decided on its newest versions."""

    def term(params: dict[str, Any]) -> str:
        params |= {
            "ro_org": org,
            "ro_ns": namespace,
            "ro_key": rules.target_key(org, namespace, key),
        }
        return (
            "(namespace, source_uri) IN (SELECT namespace, source_uri"
            f" FROM {TARGETS_TABLE} FINAL WHERE org = {{ro_org:String}}"
            " AND target_namespace = {ro_ns:String} AND target_key = {ro_key:UInt64}"
            " AND kind = 'rests_on' AND tombstoned_at IS NULL)"
        )

    return term


async def resting_pages(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    limit: int,
    after: tuple[str, str] | None = None,
    ch: _CHClient | None = None,
) -> list[tuple[str, str]]:
    """(namespace, source_uri) of the documents with a live rests_on edge to any of the
    decisions `keys` of `namespace`, in that order, at most `limit`, with `after` only
    those that sort after it, compared column by column so the primary index reads only
    the range past it: a prefix read of the reverse table, decided on its newest
    versions, as `resting_term` reads one key. A read of one key reads the rows it takes
    and up to three granules of each part around them (`REVERSE_IN_ORDER`), so its reads
    on from a cursor read its rows once, plus up to three granules of each part per read;
    a read of several keys reads and sorts every row of each past the cursor."""
    if not keys:
        return []
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "tk": sorted({rules.target_key(org, namespace, k) for k in keys}),
        "lim": limit,
    }
    past = ""
    if after is not None:
        past = " AND " + after_key_sql(("namespace", "source_uri"), ("String", "String"))
        params |= after_key_params(after)
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT DISTINCT namespace, source_uri FROM {TARGETS_TABLE} FINAL
        WHERE org = {{org:String}} AND target_namespace = {{ns:String}}
          AND target_key IN {{tk:Array(UInt64)}} AND kind = 'rests_on'
          AND tombstoned_at IS NULL{past}
        ORDER BY namespace, source_uri
        LIMIT {{lim:UInt32}}{_in_order(params["tk"])}
        """,
        params,
    )
    return [(str(r["namespace"]), str(r["source_uri"])) for r in rows]


async def rests_on_namespaces(
    refused: Collection[str], *, ch: _CHClient | None = None
) -> list[tuple[str, str]]:
    """(org, target_namespace) of every live rests_on edge, the orgs in `refused` left
    out, sorted. No FINAL: an ended edge's namespace stays a candidate until a merge,
    which costs one quiet check."""
    rows = await (ch or _default_client()).query_all(
        f"""SELECT org, target_namespace FROM {TARGETS_TABLE}
        WHERE kind = 'rests_on' AND tombstoned_at IS NULL
          AND org NOT IN {{refused:Array(String)}}
        GROUP BY org, target_namespace ORDER BY org, target_namespace""",
        {"refused": sorted(refused)},
    )
    return [(str(r["org"]), str(r["target_namespace"])) for r in rows]


# One org's link probes: per target namespace, the newest rests_on version the reverse
# table holds. A merge keeps each key's highest version, so a probe moves only when an
# edge into the namespace is written or ended, never by a merge (a count() would move
# with merges). No namespace list is bound: a namespace whose first rests_on edge was
# just written is a target in the next pass.
_LINK_PROBES_SQL = f"""
SELECT target_namespace, max(version) AS v
FROM {TARGETS_TABLE}
PREWHERE org = {{org:String}} AND kind = 'rests_on'
GROUP BY target_namespace"""


async def link_probes(org: str, *, ch: _CHClient | None = None) -> dict[str, int]:
    """target namespace -> its probe, for every namespace one of the org's rests_on rows
    names (live or ended), in one statement: the decision-link pass's list of the org's
    targets and the change signal of their edges."""
    rows = await (ch or _default_client()).query_all(_LINK_PROBES_SQL, {"org": org})
    return {str(r["target_namespace"]): int(r["v"]) for r in rows}


# The target keys among {keys} that an edge with a live rests_on row names, with how many
# such edges. No FINAL: an ended edge whose older live row a merge has not removed yet
# still counts, which costs one plan that finds no edge.
_LINKED_AMONG_SQL = f"""
SELECT target_key, uniqExact(edge_id) AS edges
FROM {TARGETS_TABLE}
PREWHERE org = {{org:String}} AND target_namespace = {{ns:String}}
  AND target_key IN {{keys:Array(UInt64)}}
WHERE kind = 'rests_on' AND tombstoned_at IS NULL
GROUP BY target_key"""


async def linked_among(
    org: str, namespace: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """decision key -> the edges with a live row naming it, for the keys of `keys` a
    rests_on edge names (absent otherwise). A hash two keys share answers both, which
    costs a plan."""
    by_hash: dict[int, list[str]] = {}
    for k in sorted(set(keys)):
        by_hash.setdefault(rules.target_key(org, namespace, k), []).append(k)
    out: dict[str, int] = {}
    for part in ch_params.chunks(sorted(by_hash)):
        rows = await (ch or _default_client()).query_all(
            _LINKED_AMONG_SQL, {"org": org, "ns": namespace, "keys": part}
        )
        for r in rows:
            for k in by_hash.get(int(r["target_key"]), ()):
                out[k] = int(r["edges"])
    return out


# The oldest live rests_on version into a namespace: a cold start's floor when the
# decision-link pass holds no low-water mark yet.
_OLDEST_LIVE_SQL = f"""
SELECT min(version) AS v
FROM {TARGETS_TABLE}
PREWHERE org = {{org:String}} AND target_namespace = {{ns:String}}
WHERE kind = 'rests_on' AND tombstoned_at IS NULL"""


async def oldest_live_version(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """The oldest version among the live rests_on rows into `namespace`, epoch ns; 0 with
    none. No FINAL: an older row of an edge rewritten since answers an earlier floor,
    which reads more history and misses nothing."""
    rows = await (ch or _default_client()).query_all(
        _OLDEST_LIVE_SQL, {"org": org, "ns": namespace}
    )
    return int(rows[0]["v"] or 0) if rows else 0


# The next target keys of a namespace's live rests_on edges after {after}, in sort-key
# order: the rolling sweep's slice.
_LINKED_SLICE_SQL = f"""
SELECT DISTINCT target_key
FROM {TARGETS_TABLE}
PREWHERE org = {{org:String}} AND target_namespace = {{ns:String}} AND target_key > {{after:UInt64}}
WHERE kind = 'rests_on' AND tombstoned_at IS NULL
ORDER BY target_key
LIMIT {{limit:UInt32}}"""


async def linked_slice(
    org: str, namespace: str, *, after: int, limit: int, ch: _CHClient | None = None
) -> tuple[list[LinkRow], int | None]:
    """The live rests_on edges of the next `limit` target keys after `after` (0: the
    namespace's start), and the last target key read, None past the namespace's last."""
    rows = await (ch or _default_client()).query_all(
        _LINKED_SLICE_SQL, {"org": org, "ns": namespace, "after": after, "limit": limit}
    )
    found = [int(r["target_key"]) for r in rows]
    if not found:
        return [], None
    edges = await rests_on_edges(org, namespace, found, ch=ch)
    return edges, (found[-1] if len(found) >= limit else None)


async def rests_on_edges(
    org: str, namespace: str, target_keys: Sequence[int], *, ch: _CHClient | None = None
) -> list[LinkRow]:
    """Every live rests_on edge into `namespace` whose target key is one of `target_keys`
    (the sweep knows its keys by hash alone; `naming` serves a decision key): the reverse
    table's prefix (org, target_namespace, target_key IN, kind) for their edge keys, then
    this table's newest versions by those keys. No LIMIT: the sweep plans each document
    resting on a key it reads, and the prefix bounds the read to those keys' edges."""
    out: list[LinkRow] = []
    for part in ch_params.chunks(sorted(set(target_keys))):
        rows = await (ch or _default_client()).query_all(
            f"""
            SELECT * FROM {TABLE} FINAL
            WHERE org = {{org:String}} AND kind = 'rests_on'
              AND (org, namespace, source_uri, kind, edge_id) IN (
                  SELECT org, namespace, source_uri, kind, edge_id FROM {TARGETS_TABLE}
                  WHERE org = {{org:String}} AND target_namespace = {{ns:String}}
                    AND target_key IN {{tk:Array(UInt64)}} AND kind = 'rests_on'
                    AND tombstoned_at IS NULL)
              AND target_namespace = {{ns:String}} AND tombstoned_at IS NULL
            """,
            {"org": org, "ns": namespace, "tk": part},
        )
        out += [_row(r) for r in rows]
    return out


async def indexed_keys(
    org: str, page: Sequence[LinkRow], *, ch: _CHClient | None = None
) -> set[EdgeKey]:
    """S11: the edges of `page` naming a target whose reverse row exists, each looked up by
    the reverse table's whole sort key (any version is enough)."""
    keys = sorted(
        {
            (
                r["target_namespace"],
                int(r["target_key"]),
                r["kind"],
                r["namespace"],
                r["source_uri"],
                r["edge_id"],
            )
            for r in page
            if r["target_key"]
        }
    )
    out: set[EdgeKey] = set()
    for part in ch_params.chunks(keys):
        rows = await (ch or _default_client()).query_all(
            f"SELECT DISTINCT namespace, source_uri, kind, edge_id FROM {TARGETS_TABLE}"
            " WHERE org = {org:String}"
            " AND (target_namespace, target_key, kind, namespace, source_uri, edge_id)"
            f" IN {{keys:Array({_KEY_TUPLE})}} LIMIT {{n:UInt32}}",
            {"org": org, "keys": part, "n": len(part)},
        )
        out |= {
            (str(r["namespace"]), str(r["source_uri"]), str(r["kind"]), str(r["edge_id"]))
            for r in rows
        }
    return out


async def next_org(after: str, *, ch: _CHClient | None = None) -> str | None:
    """S3a: the first org above `after` that holds edges."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT org FROM {TABLE} WHERE org > {{after:String}} ORDER BY org LIMIT 1",
        {"after": after},
    )
    return str(rows[0]["org"]) if rows else None


async def slice_end(
    org: str, after: EdgeKey | None, n: int, *, ch: _CHClient | None = None
) -> EdgeKey | None:
    """S3b: the key of the `n`-th row version after `after` in the org (None: fewer left),
    read without FINAL in the sort key's own order."""
    params: dict[str, Any] = {"skip": n - 1}
    where = key_range_where(KEY, org, after, None, params)
    rows = await (ch or _default_client()).query_all(
        f"SELECT namespace, source_uri, kind, edge_id FROM {TABLE} WHERE 1{where}"
        " ORDER BY namespace, source_uri, kind, edge_id LIMIT 1 OFFSET {skip:UInt32}",
        params,
    )
    if not rows:
        return None
    r = rows[0]
    return (str(r["namespace"]), str(r["source_uri"]), str(r["kind"]), str(r["edge_id"]))


async def page(
    org: str,
    after: EdgeKey | None,
    upto: EdgeKey | None,
    *,
    n: int,
    ch: _CHClient | None = None,
) -> list[LinkRow]:
    """S3c: the live edges of the slice (`after`, `upto`]."""
    params: dict[str, Any] = {"n": n}
    where = key_range_where(KEY, org, after, upto, params)
    rows = await (ch or _default_client()).query_all(
        f"SELECT * FROM {TABLE} FINAL WHERE 1{where} AND tombstoned_at IS NULL LIMIT {{n:UInt32}}",
        params,
    )
    return [_row(r) for r in rows]


async def insert(rows: Sequence[LinkRow], *, ch: _CHClient | None = None) -> None:
    """S4: every version of one wave in one synchronous insert; the view writes the
    reverse rows inside it, and a retried block still reaches the view."""
    if not rows:
        return
    await (ch or _default_client()).insert(
        TABLE, [dict(r) for r in rows], settings=ch_writes.mirrored_insert_settings()
    )


class DerivedSource(TypedDict):
    """One live `derived_from` edge of a live document and the source it names."""

    source_uri: str  # the document that declares the edge
    edge_id: str
    target_namespace: str  # the source's address; '' on a scrubbed edge
    target_uri: str
    scrubbed: bool  # an erasure scrubbed the source from the edge (`target_key` 0)


async def derived_sources(
    org: str,
    namespace: str,
    *,
    after: tuple[str, str] | None,
    limit: int,
    source_uri: str = "",
    ch: _CHClient | None = None,
) -> list[DerivedSource]:
    """Each live `derived_from` edge of a live document and the source it names, whatever
    the edge's stored state, after `after` (source_uri, edge id as text) in that order, at
    most `limit`: `derived_from_gone` judges each source for its caller, so which edges it
    reads never follows a source's state. The order and the cursor both compare the id as
    text. A live document the request may not read (`label_scope`) has none: an edge is
    matched to its document by namespace and address, so a document the request reads
    under the target or its shadow lends none of its liveness to the edges of a hidden one
    at the same address. The read scans the namespace by its names, so it holds the
    request's store figures back by its scope (`request_work.decided_scope`)."""
    one = " AND source_uri = {uri:String}" if source_uri else ""
    since = (
        f" AND {after_key_sql(('source_uri', 'toString(edge_id)'), ('String', 'String'))}"
        if after
        else ""
    )
    params: dict[str, Any] = {
        "org": org,
        "uri": source_uri,
        "limit": int(limit),
        **after_key_params(after or ()),
    }
    scope = await request_work.decided_scope(org, [namespace])
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT source_uri, toString(edge_id) AS edge, target_namespace, target_uri,
               target_key = 0 AS scrubbed
        FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND {label_scope.key_sql(scope, params)}
          AND kind = 'derived_from' AND tombstoned_at IS NULL
          AND (namespace, source_uri) IN (SELECT namespace, source_uri FROM loom.documents FINAL
                                          WHERE org = {{org:String}}
                                            AND {label_scope.namespaces_sql(scope, params)}{one}
                                            AND superseded_at IS NULL){one}{since}
        ORDER BY source_uri, toString(edge_id)
        LIMIT {{limit:UInt32}}
        """,
        params,
    )
    return [
        DerivedSource(
            source_uri=str(r["source_uri"]),
            edge_id=str(r["edge"]),
            target_namespace=str(r["target_namespace"]),
            target_uri=str(r["target_uri"]),
            scrubbed=bool(r["scrubbed"]),
        )
        for r in rows
    ]
