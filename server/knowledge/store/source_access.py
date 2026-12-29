"""Read evidence for checked mirror legs; every key is scoped by org and namespace."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any, NamedTuple

from clickhouse_connect.driver.exceptions import DatabaseError

from server.core import ch_params, pg
from server.core.ch import decision_reads
from server.core.ch_errors import TOO_MANY_ROWS_CODE, error_code
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.domain.assigned_source import ASSIGNMENT
from server.knowledge.domain.group_cap import ALL_READERS, CAP_GROUP
from server.knowledge.domain.serving import Serving
from server.knowledge.domain.source_bindings import WORKER_ASSIGNMENT, WORKER_HISTORY
from server.knowledge.domain.source_fields import DATE_KEY, dated_at
from server.knowledge.store import pg_sources
from server.knowledge.store.group_members import GROUPS
from server.knowledge.store.pg_documents import decode_row
from server.knowledge.store.source_documents import COPY_SOURCE_SQL, MIRROR_COPY_SQL
from server.settings import settings

# Past either bound a conversation's members read as unknown.
CONVERSATION_LISTS_MAX = 2  # not a setting: the lists one conversation's copies hold mid-turn
CONVERSATION_ROWS_MAX = 200_000  # not a setting: the rows of its key range one read takes

# Content and arbitrary metadata are read only after admission, at the checked version.
_METADATA = (
    "org",
    "namespace",
    "source_uri",
    "doc_id",
    "title",
    "tags",
    "version",
    "revision",
    "access_json",
    "superseded_at",
    "ingested_at",
    "content_sha256",
    "format",
    "parser",
    "coverage",
    "ingestion_id",
    "artifact_sha256",
    "blob_path",
    "blob_size",
    "blob_content_type",
    "original_filename",
    "blob_erased_at",
)


# A worker row whose raw registration (`mcp_worker_source.encode_worker_source`) asks for an
# owner-only copy; `decode_worker_source` still decides.
_REGISTRATION = "JSONExtractString(config_json, 'worker_registration')"
_COPIED_WORKER = (
    f"(credential_mode = 'worker' AND JSONExtractString({_REGISTRATION}, 'mode') "
    f"IN ('snapshot', 'selected_refresh') "
    f"AND JSONExtractString({_REGISTRATION}, 'reader_policy') = 'owner_only')"
)


# A source assigned to a worker subject, whose copies a mirrored one keeps in the mirror;
# `decode_assigned_source` still decides.
_ASSIGNED_MIRRORED = (
    f"({WORKER_ASSIGNMENT} AND worker_subject != '' AND JSONHas(config_json, '{ASSIGNMENT}'))"
)


def _assigned(row: dict[str, Any]) -> bool:
    """`_ASSIGNED_MIRRORED` over a Postgres row, read in Python."""
    try:
        outer = json.loads(str(row.get("config_json") or ""))
    except (ValueError, RecursionError):
        return False
    return (
        row["credential_mode"] == "worker"
        and not row.get("owner_subject")
        and bool(row.get("worker_subject"))
        and isinstance(outer, dict)
        and ASSIGNMENT in outer
    )


def _copied_worker(config_json: str) -> bool:
    """`_COPIED_WORKER` over a worker row's config, read in Python for the Postgres rows."""
    try:
        outer = json.loads(config_json)
        raw = outer.get("worker_registration") if isinstance(outer, dict) else None
        registration = json.loads(raw) if isinstance(raw, str) else None
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(registration, dict)
        and registration.get("mode") in ("snapshot", "selected_refresh")
        and registration.get("reader_policy") == "owner_only"
    )


# The one key of a head's metadata read before admission: the source's date, for the
# `dated_at` a ClickHouse row carries as a column (`metadata`).
_PG_SOURCE_DATE = (
    "CASE WHEN pg_input_is_valid(h.row ->> 'metadata', 'jsonb') "
    f"THEN (h.row ->> 'metadata')::jsonb ->> '{DATE_KEY}' END"
)


class ReadHead(NamedTuple):
    row: dict[str, Any]
    serving: Serving


def _dated(row: dict[str, Any], source_date: object) -> dict[str, Any]:
    """A head's row with its `dated_at`; a row with no write time gets none."""
    if isinstance(row.get("ingested_at"), datetime):
        row["dated_at"] = dated_at(source_date, row["ingested_at"])
    return row


async def active_sources(
    org: str,
    namespaces: list[str],
    *,
    workers: bool = False,
    mappings: bool = False,
    observed: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The active mirrored registrations: the native ones and those assigned to a worker
    subject (a row with a `worker_subject`), and with `workers` the worker rows whose
    stored registration names an owner-only copy mode too, each worker row decoded by the
    caller before it trusts one; with `observed`, the observed ones too, whose copies the
    mirror also holds. A live worker row has no copy, so it is left out here. Each row's
    `access` says which of the two it is.
    Each row's `discover_org_wide` is whether its stored options set the switch to true,
    as `sources.discovers_org_wide` reads it, its `recheck_after_s` the recheck age they
    hold, 0 for none or for a value not written as a whole number, as
    `sources.recheck_after` reads it, and its `group_evidence` the stored value of that
    option as JSON text ('' for none, `sources.group_evidence_value`). Its `kind` and
    `source_kind` name the reader a recheck of its copies asks. With `mappings` its
    `options_json` carries the stored options, whose `reads_as` the caller decodes
    (`sources.stored_reads_as`)."""
    if not namespaces:
        return []
    if pg.enabled():
        found = await _pg_active(org, namespaces, workers, mappings=mappings, observed=observed)
        return [{k: v for k, v in r.items() if k != "config_json"} for r in found]
    return await (ch or _default_client()).query_all(
        "SELECT namespace, name, kind, source_kind, credential_mode, access, "
        "toString(source_id) AS source_id, owner_subject, worker_subject, "
        "JSONExtractRaw(options_json, 'discover_org_wide') = 'true' AS discover_org_wide, "
        # `JSONExtractInt` alone reads 60.5 and "60" as 60.
        "if(JSONType(options_json, 'recheck_after_s') = 'Int64', "
        "JSONExtractInt(options_json, 'recheck_after_s'), 0) AS recheck_after_s, "
        "JSONExtractRaw(options_json, 'group_evidence') AS group_evidence"
        f"{', options_json' if mappings else ''} FROM loom.knowledge_sources FINAL "
        f"WHERE {_active_where(workers, observed)} ORDER BY namespace, name",
        params={"org": org, "names": sorted(set(namespaces))},
    )


async def holds_active_sources(
    org: str,
    namespaces: list[str],
    *,
    workers: bool = False,
    observed: bool = False,
    ch: _CHClient | None = None,
) -> bool:
    """Whether `namespaces` hold a registration `active_sources` returns, read by one
    statement that stops at the first row."""
    if not namespaces:
        return False
    if pg.enabled():
        return bool(await _pg_active(org, namespaces, workers, observed=observed))
    row = await (ch or _default_client()).query_one(
        "SELECT 1 AS held FROM loom.knowledge_sources FINAL "
        f"WHERE {_active_where(workers, observed)} LIMIT 1",
        {"org": org, "names": sorted(set(namespaces))},
    )
    return row is not None


def _active_where(workers: bool, observed: bool) -> str:
    """The WHERE of `active_sources` over loom.knowledge_sources, binding `org` and
    `names`."""
    native = f"NOT {WORKER_HISTORY}"
    rows = (
        f"({native} OR {_COPIED_WORKER} OR {_ASSIGNED_MIRRORED})"
        if workers
        else f"({native} OR {_ASSIGNED_MIRRORED})"
    )
    access = "access IN ('mirrored', 'observed')" if observed else "access = 'mirrored'"
    return (
        "org = {org:String} AND namespace IN {names:Array(String)} "
        f"AND active AND {access} AND {rows}"
    )


async def _pg_active(
    org: str,
    namespaces: list[str],
    workers: bool,
    *,
    mappings: bool = False,
    observed: bool = False,
) -> list[dict[str, Any]]:
    """The Postgres rows `active_sources` returns, each with its `config_json`."""
    found = await pg_sources.mirrored_registrations(
        org, namespaces, mappings=mappings, observed=observed
    )
    return [
        r
        for r in found
        if r["credential_mode"] != "worker"
        or _assigned(r)
        or (workers and _copied_worker(str(r["config_json"])))
    ]


async def listings(
    org: str, pairs: list[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    if not pairs:
        return []
    return await (ch or _default_client()).query_all(
        "SELECT namespace, source_id, started_at, crawl_generation "
        "FROM loom.knowledge_source_listings FINAL "
        "WHERE org = {org:String} AND (namespace, source_id) "
        "IN {pairs:Array(Tuple(String, String))} "
        "LIMIT {limit:UInt32}",
        params={"org": org, "pairs": sorted(set(pairs)), "limit": len(set(pairs))},
    )


async def metadata(
    org: str, pairs: list[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The documents' rows at `pairs` (namespace, source URI), read a form field's worth
    of addresses at a time, so any number of them can be read."""
    wanted = sorted(set(pairs))
    return await query_all_sliced(
        ch or _default_client(),
        f"SELECT {', '.join(_METADATA)}, dated_at FROM loom.documents FINAL "
        "WHERE org = {org:String} AND (namespace, source_uri) "
        "IN {pairs:Array(Tuple(String, String))} "
        "LIMIT {limit:UInt32}",
        {"org": org, "pairs": wanted, "limit": len(wanted)},
        "pairs",
    )


async def hashed_addresses(
    org: str, pairs: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[tuple[str, str]]:
    """The (namespace, source URI) of each document whose namespace and the hex SHA-256 of
    whose address make one of the (namespace, hash) `pairs`, once each: the copies an
    audit row names by hash (`audit_label.item_entry`). Decision statements, since a
    reader is served the row only once the list of the copy found admits it; the pairs are
    bound a part at a time, each fitting one form field (`ch_params.chunks`). No column
    holds the hash, so a statement reads the addresses of every copy its part's mirrors
    hold, and stops once it found one copy for each pair."""
    rows: list[dict[str, Any]] = []
    with decision_reads():
        for part in ch_params.chunks(sorted({(ns, digest) for ns, digest in pairs})):
            rows += await (ch or _default_client()).query_all(
                "SELECT DISTINCT namespace, source_uri FROM loom.documents "
                "WHERE org = {org:String} AND namespace IN {mirrors:Array(String)} "
                "AND (namespace, lower(hex(SHA256(source_uri)))) "
                "IN {pairs:Array(Tuple(String, String))} "
                "LIMIT {limit:UInt32}",
                params={
                    "org": org,
                    "mirrors": sorted({namespace for namespace, _ in part}),
                    "pairs": part,
                    "limit": len(part),
                },
            )
    return [(str(r["namespace"]), str(r["source_uri"])) for r in rows]


async def group_members(
    org: str,
    groups: list[tuple[str, str, str]],
    emails: frozenset[str],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The membership rows of the (mirror, source id, group) `groups`, each with whether
    it names one of the reader's verified `emails` (`holds`, each member compared with
    its spaces trimmed and lower-cased), and for an over-cap row (group `CAP_GROUP`)
    whether it names every reader (`everyone`). No member leaves the store."""
    return await _group_members(org, groups, sorted(emails), named=False, ch=ch)


async def named_group_members(
    org: str,
    groups: list[tuple[str, str, str]],
    emails: frozenset[str],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """`group_members` read once for several readers, whose verified addresses `emails`
    holds: each row also says which of `emails` it names (`named`). No other member leaves
    the store. The addresses are bound a part at a time, as the groups are, each fitting
    one form field (`ch_params.chunks`), and each row's `holds` and `named` are joined
    across the parts."""
    merged: dict[tuple[str, str, str], dict[str, Any]] = {}
    for part in list(ch_params.chunks(sorted(emails))) or [[]]:
        for row in await _group_members(org, groups, part, named=True, ch=ch):
            key = (row["namespace"], row["source_id"], row["group"])
            held = merged.setdefault(key, {**row, "holds": False, "named": []})
            held["holds"] = held["holds"] or bool(row["holds"])
            held["named"] += row["named"]
    return list(merged.values())


async def _group_members(
    org: str,
    groups: list[tuple[str, str, str]],
    emails: Sequence[str],
    *,
    named: bool,
    ch: _CHClient | None,
) -> list[dict[str, Any]]:
    """The rows of `groups`, bound a part at a time, each fitting one form field
    (`ch_params.chunks`): one statement per part."""
    which = (
        "arrayIntersect(arrayMap(m -> lowerUTF8(trimBoth(m)), members), "
        "{emails:Array(String)}) AS named, "
        if named
        else ""
    )
    rows: list[dict[str, Any]] = []
    for part in ch_params.chunks(sorted(set(groups))):
        rows += await (ch or _default_client()).query_all(
            "SELECT namespace, source_id, `group`, read_at, deleted, "
            "arrayExists(m -> lowerUTF8(trimBoth(m)) IN {emails:Array(String)}, members) "
            f"AS holds, {which}"
            "`group` = {cap_group:String} AND has(members, {all:String}) AS everyone "
            f"FROM {GROUPS} FINAL WHERE org = {{org:String}} "
            "AND (namespace, source_id, `group`) IN {groups:Array(Tuple(String, String, String))} "
            "LIMIT {limit:UInt32}",
            params={
                "org": org,
                "groups": part,
                "emails": list(emails),
                "cap_group": CAP_GROUP,
                "all": ALL_READERS,
                "limit": len(part),
            },
        )
    return rows


async def group_member_lists(
    org: str,
    groups: list[tuple[str, str, str]],
    *,
    most: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The membership rows of the (mirror, source id, group) `groups`: each with how many
    distinct members it holds (`n`, each compared with its spaces trimmed and lower-cased)
    and, only when that is at most `most`, those members (`members`; [] past it), so a
    group larger than a binding admits never leaves the store. Decision statements, for a
    binding's dry run and the read-time check of a group audience
    (`audience_admission.bind`), whose members decide what it reads; the groups are bound
    a part at a time, each fitting one form field (`ch_params.chunks`)."""
    rows: list[dict[str, Any]] = []
    with decision_reads():
        for part in ch_params.chunks(sorted(set(groups))):
            rows += await (ch or _default_client()).query_all(
                "SELECT namespace, source_id, `group`, read_at, deleted, length(listed) AS n, "
                "if(n <= {most:UInt32}, listed, []) AS members FROM ("
                "SELECT namespace, source_id, `group`, read_at, deleted, "
                "arrayDistinct(arrayFilter(m -> m != '', "
                "arrayMap(m -> lowerUTF8(trimBoth(m)), members))) AS listed "
                f"FROM {GROUPS} FINAL WHERE org = {{org:String}} "
                "AND (namespace, source_id, `group`) IN "
                "{groups:Array(Tuple(String, String, String))}"
                ") LIMIT {limit:UInt32}",
                params={"org": org, "groups": part, "most": most, "limit": len(part)},
            )
    return rows


async def distinct_lists(
    org: str, mirror: str, source_id: str, *, most: int, ch: _CHClient | None = None
) -> list[dict[str, Any]] | None:
    """The distinct access lists of the source's live copies in `mirror`, each once
    (`list_json`, one copy's) with how many copies hold it (`n`), the most held first:
    grouped by what decides whom a list admits (its keys, groups, owner and presenter set),
    never by when it was read. The list takes an alias no column has: a SELECT alias holds
    in the whole statement, so `access_json` would make the GROUP BY read the aggregate
    (code 184). None when there are more than `most`, or when the mirror
    holds more rows than `knowledge_source_reads_as_count_max_rows_to_read`, which
    ClickHouse refuses from the parts' index before it reads. One statement over the
    mirror's key range, for a binding's dry run: the counts leave it, never a list."""
    try:
        rows = await (ch or _default_client()).query_all(
            "SELECT any(access_json) AS list_json, count() AS n "
            "FROM loom.documents FINAL WHERE org = {org:String} "
            "AND namespace = {mirror:String} AND superseded_at IS NULL "
            f"AND {MIRROR_COPY_SQL} AND {COPY_SOURCE_SQL} = {{source:String}} "
            "GROUP BY access_keys, JSONExtract(access_json, 'groups', 'Array(String)'), "
            "JSONExtractString(access_json, 'owner'), "
            "JSONExtractString(access_json, 'presenters') "
            "ORDER BY n DESC LIMIT {limit:UInt32}",
            params={"org": org, "mirror": mirror, "source": source_id, "limit": most + 1},
            settings={
                "max_rows_to_read": settings.knowledge_source_reads_as_count_max_rows_to_read,
                "read_overflow_mode": "throw",
            },
        )
    except DatabaseError as e:
        if error_code(e) != TOO_MANY_ROWS_CODE:
            raise
        return None
    return None if len(rows) > most else rows


async def conversation_lists(
    org: str, mirror: str, source_id: str, prefix: str, *, ch: _CHClient | None = None
) -> list[str] | None:
    """The distinct stored access lists (`access_json`) of a chat source's live copies of
    one conversation in `mirror`: those whose address starts with `prefix`, the
    conversation's (`slack.channel_prefix`), as the storage authority holds them, so a
    list committed and not yet published under the Postgres authority is read
    (`_pg_conversation_lists`). A sync writes every copy of a conversation under its one
    member list, so a turn that rewrote them answers one; [] when the mirror holds none.
    None when they hold more than CONVERSATION_LISTS_MAX, or the conversation's key range
    more than CONVERSATION_ROWS_MAX rows, which ClickHouse refuses from the parts' index
    before it reads. One decision statement on the key's prefix, for the read-time check
    of a binding's conversation: the caller keeps the list's addresses in the process and
    serves neither them nor the list."""
    if pg.enabled():
        return await _pg_conversation_lists(org, mirror, source_id, prefix)
    try:
        with decision_reads():
            rows = await (ch or _default_client()).query_all(
                "SELECT DISTINCT access_json FROM loom.documents FINAL "
                "WHERE org = {org:String} AND namespace = {mirror:String} "
                "AND startsWith(source_uri, {prefix:String}) "
                f"AND superseded_at IS NULL AND {MIRROR_COPY_SQL} "
                f"AND {COPY_SOURCE_SQL} = {{source:String}} LIMIT {{limit:UInt32}}",
                params={
                    "org": org,
                    "mirror": mirror,
                    "prefix": prefix,
                    "source": source_id,
                    "limit": CONVERSATION_LISTS_MAX + 1,
                },
                settings={
                    "max_rows_to_read": CONVERSATION_ROWS_MAX,
                    "read_overflow_mode": "throw",
                },
            )
    except DatabaseError as e:
        if error_code(e) != TOO_MANY_ROWS_CODE:
            raise
        return None
    lists = [str(r["access_json"]) for r in rows]
    return None if len(lists) > CONVERSATION_LISTS_MAX else lists


# The conversation's key range read at most $6 rows deep (`n`, how many were), and the
# distinct lists of the live copies of source $5 among them; one row with no list for none.
_PG_CONVERSATION_LISTS = (
    "WITH span AS MATERIALIZED (SELECT h.row -> 'access_json' AS access_json, "
    "NOT h.deleted AND h.row ->> 'superseded_at' IS NULL AND length(h.source_uri) > 37 "
    "AND right(h.source_uri, 37) = '#' || $5::text AS live FROM loom.knowledge_heads h "
    "WHERE h.org = $1 AND h.namespace = $2 AND h.source_uri >= $3 AND h.source_uri < $4 "
    "LIMIT $6) "
    "SELECT c.n, d.access_json FROM (SELECT count(*) AS n FROM span) c "
    "LEFT JOIN (SELECT DISTINCT access_json FROM span WHERE live LIMIT $7) d ON true"
)


async def _pg_conversation_lists(
    org: str, mirror: str, source_id: str, prefix: str
) -> list[str] | None:
    """`conversation_lists` from the heads under the Postgres authority, on the key's
    range: the addresses from `prefix` up to the prefix with its last character raised by
    one, which the columns' bytewise order (COLLATE "C") makes the addresses under it."""
    if pg.unstorable([org, mirror, prefix]):
        return []
    rows = await pg.fetch(
        _PG_CONVERSATION_LISTS,
        org,
        mirror,
        prefix,
        prefix[:-1] + chr(ord(prefix[-1]) + 1),
        source_id,
        CONVERSATION_ROWS_MAX + 1,
        CONVERSATION_LISTS_MAX + 1,
    )
    if int(rows[0]["n"]) > CONVERSATION_ROWS_MAX:
        return None
    lists = [str(pg.restore_text(r["access_json"])) for r in rows if r["access_json"] is not None]
    return None if len(lists) > CONVERSATION_LISTS_MAX else lists


async def count_named(
    org: str,
    mirror: str,
    source_ids: Sequence[str],
    emails: Sequence[str],
    groups: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, int]] | None:
    """For each of `source_ids`, how many of its live copies in `mirror` hold an access
    list naming each of `emails` (`user:<email>`) or `groups` (`group:<name>`), each named
    as a `reads_as` mapping names it; a source or a principal no copy names is absent. One
    statement over the mirror's key range, whose `access_keys` keep the copies whose list
    names one of the emails or any group before a list is read. A count for a preview,
    from the rows ClickHouse holds under either authority. A copy's source id is a suffix
    of its URI, so the statement reads the mirror whole, about 260 bytes a row: None when
    that is more than `knowledge_source_reads_as_count_max_rows_to_read` rows, which
    ClickHouse refuses from the parts' index before it reads, and nothing is counted."""
    if not source_ids or not (emails or groups):
        return {}
    sources = sorted(set(source_ids))
    email_keys = [f"e:{e}" for e in sorted(set(emails))]
    try:
        rows = await (ch or _default_client()).query_all(
            "SELECT source_id, named, count() AS n FROM ("
            f"SELECT {COPY_SOURCE_SQL} AS source_id, arrayJoin(arrayConcat("
            "arrayMap(k -> concat('user:', substring(k, 3)), "
            "arrayFilter(k -> has({email_keys:Array(String)}, k), access_keys)), "
            "arrayMap(g -> concat('group:', g), arrayFilter(g -> has({groups:Array(String)}, g), "
            "arrayDistinct(JSONExtract(access_json, 'groups', 'Array(String)')))))) AS named "
            "FROM loom.documents FINAL WHERE org = {org:String} "
            "AND namespace = {mirror:String} AND superseded_at IS NULL "
            f"AND {MIRROR_COPY_SQL} AND {COPY_SOURCE_SQL} IN {{sources:Array(String)}} "
            "AND hasAny(access_keys, {keys:Array(String)})"
            ") GROUP BY source_id, named LIMIT {limit:UInt32}",
            params={
                "org": org,
                "mirror": mirror,
                "sources": sources,
                "email_keys": email_keys,
                "groups": sorted(set(groups)),
                "keys": email_keys + ["group"] * bool(groups),
                "limit": len(sources) * (len(email_keys) + len(set(groups))),
            },
            settings={
                "max_rows_to_read": settings.knowledge_source_reads_as_count_max_rows_to_read,
                "read_overflow_mode": "throw",
            },
        )
    except DatabaseError as e:
        if error_code(e) != TOO_MANY_ROWS_CODE:
            raise
        return None
    counted: dict[str, dict[str, int]] = {}
    for r in rows:
        counted.setdefault(str(r["source_id"]), {})[str(r["named"])] = int(r["n"])
    return counted


async def heads(org: str, pairs: list[tuple[str, str]]) -> dict[tuple[str, str], ReadHead]:
    pairs = sorted({p for p in pairs if not pg.unstorable(p)})
    if not pairs or pg.unstorable(org):
        return {}
    fields = ", ".join(f"'{col}', h.row -> '{col}'" for col in _METADATA)
    rows = await pg.fetch(
        f"SELECT h.namespace, h.source_uri, jsonb_build_object({fields}) AS row, "
        "h.deleted, h.revision, h.chunks_revision, h.chunks_version, "
        f"{_PG_SOURCE_DATE} AS source_date "
        "FROM loom.knowledge_heads h "
        "JOIN unnest($2::text[], $3::text[]) AS s(namespace, source_uri) "
        "ON (h.namespace, h.source_uri) = (s.namespace, s.source_uri) WHERE h.org = $1",
        org,
        [ns for ns, _ in pairs],
        [uri for _, uri in pairs],
    )
    return {
        (str(r["namespace"]), str(r["source_uri"])): ReadHead(
            _dated(decode_row(r["row"]), r["source_date"]),
            Serving(
                bool(r["deleted"]),
                int(r["revision"]),
                None if r["chunks_revision"] is None else int(r["chunks_revision"]),
                None if r["chunks_version"] is None else int(r["chunks_version"]),
            ),
        )
        for r in rows
    }
