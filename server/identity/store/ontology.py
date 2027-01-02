"""Repository for loom.namespace_ontology: a namespace's entity types, relation verbs and
memory-key attributes, one row per version of an entry, the newest `updated_at` current
(`version` is MATERIALIZED from it, at second resolution). The org layer's rows live
under the reserved namespace `_org` (`ontology_layers.ORG_LAYER`) of the same org.

Every statement filters on `(org, namespace)`, a prefix of the table's key, from the
caller's checked input; a namespace's reads add the `_org` range of its own org.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any, Final, NamedTuple

from server.core import ch_params
from server.core.naming import ORG_LAYER_NAME
from server.core.repo_base import _CHClient, _default_client
from server.identity.domain.ontology_reach import (
    REACH_NAMES_MAX,
    REACH_SPELLINGS_MAX,
    HeldSpelling,
)

TABLE: Final = "loom.namespace_ontology"
# The org layer's namespace (`ontology_layers.ORG_LAYER`), written into the statements as a
# literal: a token never names it, so no request parameter carries it.
ORG: Final = ORG_LAYER_NAME
# The keys the org layer holds, in any version: a superset, so a namespace row over an org
# key is read whatever its status (a follow, a hide, a copy).
_ORG_KEYS: Final = (
    f"(kind, name) IN (SELECT kind, name FROM {TABLE} "
    f"WHERE org = {{org:String}} AND namespace = '{ORG}')"
)
# The keys the namespace holds, in any version: an org row over one is read whatever its
# status, as `_ORG_KEYS` reads the namespace's.
_NAMESPACE_KEYS: Final = (
    f"(kind, name) IN (SELECT kind, name FROM {TABLE} "
    "WHERE org = {org:String} AND namespace = {ns:String})"
)
# A row that sets one of the seven relation fields (`ontology_layers.sets_relation`,
# `RelationDef.has_relation_fields`): a seed relation's copy.
RELATION_FIELDS_SET: Final = (
    "(inverse != '' OR direction != '' OR authority_class != '' OR notEmpty(from_types) "
    "OR notEmpty(to_types) OR attributes NOT IN ('', '[]') OR notEmpty(aliases))"
)
# Every column a registration writes.
ROW_COLUMNS: Final = (
    "org",
    "namespace",
    "kind",
    "name",
    "status",
    "description",
    "cardinality",
    "created_by",
    "created_at",
    "updated_at",
    "inverse",
    "direction",
    "authority_class",
    "from_types",
    "to_types",
    "attributes",
    "aliases",
    "usage_notes",
    "code_refs",
    "transitive",
    "ever_accepted",
    "entity_spec",
    "derived_json",
    "parent_type",
    "source",
)
_RELATION = "inverse, direction, authority_class, from_types, to_types, attributes, aliases"
_ENTRY = (
    "kind, name, status, description, cardinality, created_by, created_at, updated_at, "
    f"{_RELATION}, usage_notes, code_refs, transitive, ever_accepted, entity_spec, derived_json, "
    "parent_type, source"
)


async def read_entry(
    org: str, namespace: str, kind: str, name: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The stored entry of the name, any status; None when it was never registered."""
    ch = ch or _default_client()
    row: dict[str, Any] | None = await ch.query_one(
        f"SELECT {_ENTRY} FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND kind = {kind:String} AND name = {name:String} LIMIT 1",
        params={"org": org, "ns": namespace, "kind": kind, "name": name},
    )
    return row


async def read_entries(
    org: str,
    namespace: str,
    *,
    kind: str | None,
    status: str | None,
    with_org: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The rows a list of `kind` at `status` (None: every one) derives its answer from, by
    kind and then name, each with its namespace; with neither, every row of the namespace,
    which an export reads. The list filters the merged view itself, so a relation verb of
    the kind is read at every status (a seed relation's row serves a status it does not
    store, `ontology_layers.served_status`), the accepted entity types under any filter,
    which the answer's extraction offer and warnings count, and, `with_org`, every row of
    the org layer and every row of the namespace over one of its keys."""
    ch = ch or _default_client()
    where = "namespace = {ns:String}"
    params: dict[str, Any] = {"org": org, "ns": namespace}
    listed: list[str] = []
    if kind is not None:
        listed.append("kind = {kind:String}")
        params["kind"] = kind
    if status is not None:
        listed.append("(status = {status:String} OR kind = 'relation_verb')")
        params["status"] = status
    if listed:
        org_keys = f" OR {_ORG_KEYS}" if with_org else ""
        where += (
            f" AND (({' AND '.join(listed)}) OR (kind = 'entity_type' AND status = 'accepted')"
            f"{org_keys})"
        )
    if with_org:
        where = f"(({where}) OR namespace = '{ORG}')"
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT namespace, {_ENTRY} FROM {TABLE} FINAL WHERE org = {{org:String}} AND {where} "
        "ORDER BY kind, name",
        params=params,
    )
    return rows


async def read_live_code_refs(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> list[str]:
    """The code refs of the namespace's entries that are neither retired nor hidden
    (`ontology_layers.is_hidden`), by kind and then name, each entry's in its order: the
    code its vocabulary is about. Reads only the refs."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT code_refs FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND NOT startsWith(status, 'tombstoned') AND notEmpty(code_refs) ORDER BY kind, name",
        params={"org": org, "ns": namespace},
    )
    return [ref for r in rows for ref in r["code_refs"]]


async def vocabulary_namespaces(*, ch: _CHClient | None = None) -> list[tuple[str, str]]:
    """(org, namespace) of every namespace with an entry that stored code refs in some
    version: no FINAL, a superset the reconcile pass reads again per namespace."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"SELECT DISTINCT org, namespace FROM {TABLE} "
        f"WHERE notEmpty(code_refs) AND namespace != '{ORG}'"
    )
    return [(str(r["org"]), str(r["namespace"])) for r in rows]


async def stored_refs(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> dict[tuple[str, str], tuple[str, tuple[str, ...]]]:
    """(kind, name) -> (status, code refs) of each entry of the namespace that stores code
    refs: what keeps a ref row counted (an accepted entry that still stores its ref)."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"SELECT kind, name, status, code_refs FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND notEmpty(code_refs)",
        params={"org": org, "ns": namespace},
    )
    return {
        (str(r["kind"]), str(r["name"])): (str(r["status"]), tuple(r["code_refs"])) for r in rows
    }


class OrgStamp(NamedTuple):
    """The org layer as a snapshot read sees it: a fingerprint of its rows' keys,
    statuses and update times, and how many rows it holds."""

    fingerprint: int
    rows: int


# The columns a snapshot reads, the aggregate arm's defaults in their order.
_SNAPSHOT: Final = (
    "kind, name, status, cardinality, "
    "if(kind = 'entity_type', leftUTF8(description, {chars:UInt32}), '') AS description, "
    f"transitive, {_RELATION}, entity_spec, derived_json, parent_type"
)
_SNAPSHOT_DEFAULTS: Final = (
    "'' AS kind, '' AS name, '' AS status, '' AS cardinality, '' AS description, "
    "toUInt8(0) AS transitive, '' AS inverse, '' AS direction, '' AS authority_class, "
    "CAST([] AS Array(String)) AS from_types, CAST([] AS Array(String)) AS to_types, "
    "'[]' AS attributes, CAST([] AS Array(String)) AS aliases, '' AS entity_spec, "
    "'' AS derived_json, '' AS parent_type"
)
# The fingerprint of the org layer's rows: an org write changes a key's status or update
# time, so every one moves it.
_ORG_FP: Final = "groupBitXor(cityHash64(kind, name, status, updated_at))"
# The org layer's stamp, which a read's aggregate arm selects from as a subquery
# (`_stamped`): the arm's defaults alias kind, name and status, which the fingerprint would
# read in place of the columns, as `read_org_rows` does not.
_ORG_STAMP: Final = (
    f"SELECT {_ORG_FP} AS org_fp, count() AS org_rows FROM {TABLE} FINAL "
    f"WHERE org = {{org:String}} AND namespace = '{ORG}'"
)


def _stamped(rows: Sequence[dict[str, Any]]) -> tuple[list[dict[str, Any]], OrgStamp]:
    """A read's rows, and the org layer's stamp its aggregate arm answers (the row with
    no kind)."""
    stamp = OrgStamp(0, 0)
    own: list[dict[str, Any]] = []
    for r in rows:
        if r["kind"] == "":
            stamp = OrgStamp(int(r["org_fp"]), int(r["org_rows"]))
        else:
            own.append(r)
    return own, stamp


async def read_snapshot(
    org: str, namespace: str, *, chars: int, ch: _CHClient | None = None
) -> tuple[list[dict[str, Any]], OrgStamp]:
    """What the ontology cache holds, in one statement: the accepted and pending entries
    of every kind, an entity type's description cut to `chars` (the extraction prompt
    shows that much) and its entity spec, a relation verb's transitive flag and derived
    rule, and every relation verb whatever its status, so a retired relation still renders
    stored links, and every row over a key the org layer holds (a follow, a hide, a copy);
    and one aggregate row over the org layer (`OrgStamp`), so a namespace with no row still
    learns whether its org holds vocabulary, and which. A pending entry is read for the
    notes a write answers (a pending type or verb); readers of the accepted vocabulary
    test `status` themselves. An entity type's parent type builds the type tree."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT {_SNAPSHOT}, toUInt64(0) AS org_fp, toUInt64(0) AS org_rows FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        f"AND (status IN ('accepted', 'pending') OR kind = 'relation_verb' OR {_ORG_KEYS}) "
        f"UNION ALL SELECT {_SNAPSHOT_DEFAULTS}, org_fp, org_rows FROM ({_ORG_STAMP})",
        params={"org": org, "ns": namespace, "chars": chars},
    )
    own, stamp = _stamped(rows)
    own.sort(key=lambda r: (r["kind"], r["name"]))
    return own, stamp


async def read_org_rows(
    org: str, *, chars: int, ch: _CHClient | None = None
) -> tuple[list[dict[str, Any]], OrgStamp]:
    """Every row of the org layer as a snapshot reads a namespace's (`read_snapshot`), with
    its fingerprint over the same rows, so the base built from them is keyed by what it
    holds, whatever a write between the two reads changed."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT {_SNAPSHOT}, {_ORG_FP} OVER () AS org_fp FROM {TABLE} FINAL "
        f"WHERE org = {{org:String}} AND namespace = '{ORG}' ORDER BY kind, name",
        params={"org": org, "chars": chars},
    )
    if not rows:
        return [], OrgStamp(0, 0)
    return rows, OrgStamp(int(rows[0]["org_fp"]), len(rows))


async def read_relation_verbs(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> tuple[list[dict[str, Any]], OrgStamp]:
    """The relation verbs of `namespaces` at every status, each row with its namespace, as
    `read_snapshot` reads them, for many namespaces in one statement (`ch_params.one_of`
    binds a list past one form field in parts), and the org layer's stamp, which keys the
    org base those verbs lay over (`namespace_ontology.org_base`)."""
    ch = ch or _default_client()
    within, params = ch_params.one_of("namespace", namespaces, "namespaces")
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT namespace, {_SNAPSHOT}, toUInt64(0) AS org_fp, toUInt64(0) AS org_rows "
        f"FROM {TABLE} FINAL WHERE org = {{org:String}} AND {within} "
        "AND kind = 'relation_verb' "
        f"UNION ALL SELECT '' AS namespace, {_SNAPSHOT_DEFAULTS}, org_fp, org_rows "
        f"FROM ({_ORG_STAMP})",
        # `_SNAPSHOT` cuts an entity type's description alone: a verb's reads empty
        params={"org": org, "chars": 0, **params},
    )
    return _stamped(rows)


async def read_layers(
    org: str,
    namespace: str,
    *,
    keys: Sequence[tuple[str, str]],
    chars: int,
    with_org: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """What a write checks, in one statement, each row with its namespace: the accepted
    and pending rows (the pending entity types' parent types a write's checks walk, and
    every live row counts toward `namespace_ontology_entries_max`), every relation verb,
    every column, an entity type's description cut to `chars` and another's left out, and
    the rows of `keys` ((kind, name) pairs) at any status with their text whole; `with_org`,
    also every row of the namespace over a key the org layer holds, and every row of the
    org layer with its text whole, which a follow is compared with."""
    ch = ch or _default_client()
    org_keys = f"OR {_ORG_KEYS} " if with_org else ""
    scope = (
        "namespace = {ns:String} AND (status IN ('accepted', 'pending') OR kind = "
        f"'relation_verb' OR (kind, name) IN {{keys:Array(Tuple(String, String))}} {org_keys})"
    )
    if with_org:
        scope = f"(({scope}) OR namespace = '{ORG}')"
    rows: list[dict[str, Any]] = await ch.query_all(
        "SELECT namespace, kind, name, status, cardinality, created_by, created_at, updated_at, "
        f"{_RELATION}, usage_notes, code_refs, transitive, ever_accepted, entity_spec, "
        "derived_json, parent_type, source, "
        "multiIf((kind, name) IN {keys:Array(Tuple(String, String))}"
        f"{f" OR namespace = '{ORG}'" if with_org else ''}, "
        "description, kind = 'entity_type', leftUTF8(description, {chars:UInt32}), '') "
        "AS description "
        f"FROM {TABLE} FINAL "
        f"WHERE org = {{org:String}} AND {scope} "
        "ORDER BY kind, name",
        params={"org": org, "ns": namespace, "keys": list(keys), "chars": chars},
    )
    return rows


def _live_type(orgs: str) -> str:
    """The entity type rows that name a kind where they are stored: an accepted type of
    the namespace's own or a copy, or a follow of a type its org layer holds accepted,
    the org layer's rows read under `orgs`, a predicate on `org`. A follow of a type the
    org retired or holds pending applies nowhere (`ontology_layers.Term.applies`), so its
    spec names no kind. A follow whose type a spelling of the namespace's own shadows is
    still read: the namespace is then one more place an entity read or a walk looks, and
    it finds no record of the kind there."""
    return (
        "(status = 'accepted' OR (status = 'follows' AND (org, name) IN ("
        f"SELECT org, name FROM {TABLE} FINAL WHERE {orgs} AND namespace = '{ORG}' "
        "AND kind = 'entity_type' AND status = 'accepted')))"
    )


async def entity_kind_namespaces(
    org: str,
    kind: str,
    *,
    limit: int,
    after: str = "",
    namespaces: Sequence[str] | None = None,
    scope: str = "",
    scope_params: Mapping[str, Any] | None = None,
    ch: _CHClient | None = None,
) -> list[str]:
    """The namespaces of the org whose entity type `kind`, accepted or a follow of the
    org's live type (`_live_type`), carries a spec, by name, after `after`, given
    `namespaces` among them alone, and within `scope`, a filter over the column
    `namespace` that starts ` AND ` (bound in `scope_params`), at most `limit`. The org
    layer holds no spec (`org_field_not_allowed`), so `_org` is never one."""
    ch = ch or _default_client()
    params: dict[str, Any] = {**(scope_params or {}), "org": org, "kind": kind, "limit": limit}
    if after:
        scope += " AND namespace > {after:String}"
        params["after"] = after
    if namespaces is not None:
        term, bound = ch_params.one_of("namespace", sorted(set(namespaces)), "reach")
        scope += f" AND {term}"
        params |= bound
    rows = await ch.query_all(
        f"SELECT namespace FROM {TABLE} FINAL "
        f"WHERE org = {{org:String}}{scope} AND kind = 'entity_type' AND name = {{kind:String}} "
        f"AND {_live_type('org = {org:String}')} AND entity_spec != '' "
        "ORDER BY namespace LIMIT {limit:UInt32}",
        params=params,
    )
    return [str(r["namespace"]) for r in rows]


# The rows agents may be told: accepted, or a seed relation's row that applies
# (`ontology_layers.refs_live`), with usage notes or code refs.
_DELIVERABLE = (
    "status IN ('accepted', 'follows', 'unused') AND (usage_notes != '' OR notEmpty(code_refs))"
)


async def any_vocabulary(org: str, namespace: str, *, ch: _CHClient | None = None) -> bool:
    """Whether the namespace, or its org layer, may hold an entry agents are told. No
    FINAL, so an older version of an entry counts too: a yes may compile nothing, a no is
    always right, since the newest version of every entry is in some part."""
    ch = ch or _default_client()
    row = await ch.query_one(
        f"SELECT 1 AS found FROM {TABLE} "
        f"WHERE org = {{org:String}} AND namespace IN ({{ns:String}}, '{ORG}') "
        f"AND {_DELIVERABLE} LIMIT 1",
        params={"org": org, "ns": namespace},
    )
    return row is not None


async def read_vocabulary(
    org: str, namespace: str, *, chars: int, cap: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The entries agents may be told, by kind and then name, each with its namespace: the
    namespace's and its org layer's, at most `cap` of each, and the rows of both layers over
    a key the other holds, at any status, which `ontology_layers.delivered` merges (a
    namespace's follow carries its code refs, the org's row of it the term's text, notes or
    none); each description cut to `chars`, with what their line names: an entity type's
    parent type, and a relation verb's relation fields, which give its inverse; `total` on
    every row counts its namespace's, past the cap too."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT namespace, kind, name, status, transitive, {_RELATION}, derived_json, "
        "parent_type, usage_notes, code_refs, entity_spec, "
        "leftUTF8(description, {chars:UInt32}) AS description, "
        "count() OVER (PARTITION BY namespace) AS total "
        f"FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND ("
        f"(namespace = {{ns:String}} AND ({_DELIVERABLE} OR {_ORG_KEYS})) "
        f"OR (namespace = '{ORG}' AND ({_DELIVERABLE} OR {_NAMESPACE_KEYS}))) "
        "ORDER BY kind, name LIMIT {cap:UInt32} BY namespace",
        params={"org": org, "ns": namespace, "chars": chars, "cap": cap},
    )
    return rows


async def person_kind_specs(
    org: str,
    *,
    limit: int,
    after: tuple[str, str] | None = None,
    scope: str = "",
    scope_params: Mapping[str, Any] | None = None,
    ch: _CHClient | None = None,
) -> list[tuple[str, str, str]]:
    """(namespace, kind, spec) of each entity type of the org, accepted or a follow of the
    org's live type (`_live_type`), whose spec marks its records people, by namespace and
    kind, after `after` (a namespace and kind) and within `scope`, a filter over the
    column `namespace` that starts ` AND ` (bound in `scope_params`), at most `limit`."""
    params: dict[str, Any] = {**(scope_params or {}), "org": org, "limit": limit}
    if after is not None:
        scope += (
            " AND namespace >= {after_ns:String}"
            " AND (namespace, name) > ({after_ns:String}, {after_name:String})"
        )
        params |= {"after_ns": after[0], "after_name": after[1]}
    rows = await (ch or _default_client()).query_all(
        f"SELECT namespace, name, entity_spec FROM {TABLE} FINAL "
        f"WHERE org = {{org:String}}{scope} AND kind = 'entity_type' "
        f"AND {_live_type('org = {org:String}')} "
        "AND entity_spec != '' AND JSONExtractBool(entity_spec, 'person') "
        "ORDER BY namespace, name LIMIT {limit:UInt32}",
        params=params,
    )
    return [(str(r["namespace"]), str(r["name"]), str(r["entity_spec"])) for r in rows]


async def next_entity_namespace(
    org: str, namespace: str, refused: Collection[str], *, ch: _CHClient | None = None
) -> tuple[str, str] | None:
    """The first `(org, namespace)` after (`org`, `namespace`) with an entity type, accepted
    or a follow of its org's live type (`_live_type`), that carries a spec, leaving out
    the orgs `refused` lists; None past the last."""
    row = await (ch or _default_client()).query_one(
        f"SELECT org, namespace FROM {TABLE} FINAL "
        "WHERE (org > {org:String} OR (org = {org:String} AND namespace > {ns:String})) "
        "AND org NOT IN {refused:Array(String)} "
        f"AND kind = 'entity_type' AND {_live_type('org >= {org:String}')} "
        "AND entity_spec != '' "
        "ORDER BY org, namespace LIMIT 1",
        params={"org": org, "ns": namespace, "refused": sorted(refused)},
    )
    return (str(row["org"]), str(row["namespace"])) if row else None


async def insert_entry(row: Mapping[str, Any], *, ch: _CHClient | None = None) -> None:
    """Write one version of an entry; `row` holds exactly `ROW_COLUMNS`."""
    await insert_entries([row], ch=ch)


async def insert_entries(rows: Sequence[Mapping[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Write one version of each entry in one insert, so a reader sees all of them or
    none (an apply's block is one part); each row holds exactly `ROW_COLUMNS`."""
    for row in rows:
        if set(row) != set(ROW_COLUMNS):
            wrong = sorted(set(row) ^ set(ROW_COLUMNS))
            raise ValueError(f"an ontology row holds {wrong} wrongly")
    if not rows:
        return
    ch = ch or _default_client()
    await ch.insert(TABLE, [dict(row) for row in rows])


async def reach_terms(
    org: str,
    gone: Sequence[str],
    cand: Sequence[tuple[str, str]],
    seeds: Sequence[str],
    *,
    trackers: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Per candidate key of `cand`, the namespaces that copy it, hide it, and (a seed
    relation) chose their own memory-facts use of it: counts, and up to `REACH_NAMES_MAX`
    names each, over the org's namespaces but the org layer and `gone` (code and deleted
    namespaces, which inherit nothing). A copy of a seed relation is an unhidden row that
    sets a relation field; of an org term, an accepted or pending row. A tracker namespace
    (`trackers`) reads relation verbs alone, so its rows of another kind are left out."""
    left_out, gone_params = ch_params.none_of("namespace", list(gone), "gone")
    verbs_only, tracker_params = ch_params.none_of("namespace", list(trackers), "tracker")
    params: dict[str, Any] = {**gone_params, **tracker_params, "org": org, "seed": sorted(seeds)}
    keys = ch_params.bound_rows(params, "cand", ("kind", "name"), ("String", "String"), cand)
    where = (
        f"org = {{org:String}} AND namespace != '{ORG}' AND {left_out} "
        f"AND (kind, name) IN ({keys}) AND (kind = 'relation_verb' OR {verbs_only})"
    )
    n = REACH_NAMES_MAX
    rows: list[dict[str, Any]] = await (ch or _default_client()).query_all(
        "SELECT kind, name, "
        f"countIf(r_copy) AS copied_n, groupArrayIf({n})(namespace, r_copy) AS copied, "
        f"countIf(r_hid) AS hidden_n, groupArrayIf({n})(namespace, r_hid) AS hidden, "
        f"countIf(r_pin) AS pinned_n, groupArrayIf({n})(namespace, r_pin) AS pinned "
        "FROM (SELECT kind, name, namespace, startsWith(status, 'tombstoned') AS r_hid, "
        "kind = 'relation_verb' AND has({seed:Array(String)}, name) AS r_seed, "
        "r_seed AND status IN ('accepted', 'unused') AS r_pin, "
        f"NOT r_hid AND if(r_seed, {RELATION_FIELDS_SET}, status IN ('accepted', 'pending')) "
        f"AS r_copy FROM {TABLE} FINAL WHERE {where}) "
        "GROUP BY kind, name",
        params=params,
    )
    return rows


async def reach_namespaces(
    org: str, gone: Sequence[str], retired: Sequence[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Per namespace holding a row: its accepted entity types of its own (not named by an
    org type), its hidden org types, and (parent type, type) of its live entity types whose
    parent type is one of `retired`, which a retire of those leaves without one."""
    left_out, gone_params = ch_params.none_of("namespace", list(gone), "gone")
    parent, more = ch_params.one_of("parent_type", list(retired), "retired")
    params: dict[str, Any] = {**gone_params, **more, "org": org}
    org_types = (
        f"(kind, name) IN (SELECT kind, name FROM {TABLE} "
        f"WHERE org = {{org:String}} AND namespace = '{ORG}' AND kind = 'entity_type')"
    )
    rows: list[dict[str, Any]] = await (ch or _default_client()).query_all(
        "SELECT namespace, "
        f"countIf(kind = 'entity_type' AND status = 'accepted' AND NOT {org_types}) AS own_types, "
        "countIf(kind = 'entity_type' AND startsWith(status, 'tombstoned') "
        f"AND {org_types}) AS hidden_types, "
        "groupArrayIf((parent_type, name), kind = 'entity_type' "
        f"AND status IN ('accepted', 'pending') AND {parent}) AS loses_parent "
        f"FROM {TABLE} FINAL WHERE org = {{org:String}} AND namespace != '{ORG}' AND {left_out} "
        "GROUP BY namespace",
        params=params,
    )
    return rows


# A row's spellings as a namespace holds them: a follow of an org term holds only the
# aliases it adds; any other live row its name, aliases and inverse.
_SPELLINGS: Final = (
    "arrayJoin(if(status = 'follows' AND NOT has({seed:Array(String)}, name), aliases, "
    "arrayConcat([name], aliases, if(inverse = '' OR inverse = name, [], [inverse])))) "
    "AS spelling"
)


async def reach_spellings(
    org: str, gone: Sequence[str], seeds: Sequence[str], *, ch: _CHClient | None = None
) -> list[tuple[bool, str]]:
    """The distinct (is a verb, spelling) the org's namespaces hold in live rows, at most
    `REACH_SPELLINGS_MAX` + 1 (one past says the read was cut)."""
    left_out, gone_params = ch_params.none_of("namespace", list(gone), "gone")
    params: dict[str, Any] = {**gone_params, "org": org, "seed": sorted(seeds)}
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT kind = 'relation_verb' AS verb, spelling FROM ("
        f"SELECT kind, {_SPELLINGS} FROM {TABLE} FINAL "
        f"WHERE org = {{org:String}} AND namespace != '{ORG}' AND {left_out} "
        "AND status IN ('accepted', 'pending', 'unused', 'follows')) "
        f"LIMIT {REACH_SPELLINGS_MAX + 1}",
        params=params,
    )
    return [(bool(r["verb"]), str(r["spelling"])) for r in rows]


async def reach_shadows(
    org: str,
    gone: Sequence[str],
    seeds: Sequence[str],
    hits: Sequence[str],
    *,
    own: Sequence[tuple[str, str, str]] = (),
    ch: _CHClient | None = None,
) -> list[HeldSpelling]:
    """Each of `hits` a namespace holds in a live row, with the row's key, so a reach
    leaves out a namespace's own follow or copy of a term from that term's shadows alone;
    but (spelling, kind, name) of `own`, a spelling in a row of the one candidate it folds
    as, which shadows nothing (`ontology_reach.ShadowHits`)."""
    left_out, gone_params = ch_params.none_of("namespace", list(gone), "gone")
    hit, more = ch_params.one_of("spelling", list(hits), "hit")
    mine, own_params = ch_params.none_of(
        "(spelling, kind, name)", list(own), "own", of="Tuple(String, String, String)"
    )
    params: dict[str, Any] = {
        **gone_params,
        **more,
        **own_params,
        "org": org,
        "seed": sorted(seeds),
    }
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT namespace, kind, name, spelling FROM ("
        f"SELECT namespace, kind, name, {_SPELLINGS} FROM {TABLE} FINAL "
        f"WHERE org = {{org:String}} AND namespace != '{ORG}' AND {left_out} "
        f"AND status IN ('accepted', 'pending', 'unused', 'follows')) WHERE {hit} AND {mine} "
        "ORDER BY namespace, kind, name, spelling",
        params=params,
    )
    return [
        HeldSpelling(
            str(r["namespace"]),
            str(r["kind"]),
            str(r["name"]),
            str(r["spelling"]),
            r["kind"] == "relation_verb",
        )
        for r in rows
    ]
