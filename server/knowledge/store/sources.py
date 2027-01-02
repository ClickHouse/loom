"""Statements of the document-source registry (`loom.knowledge_sources`) and of
each source's sync state: a `loom.code_index_state` row under `knowledge_source:<name>`
on ClickHouse, and in Postgres mode a head of `loom.cursors` with its maps' entries in
`loom.cursor_entries` (`server/core/pg_cursors.py`), beside the `knowledge_heads` it
feeds. There each head names the registry source id it was written for, and every read
passes the id of the source it reads, so no source reads another's state.

The ClickHouse tables are ReplacingMergeTree(version): every write is a full version row
and every read uses FINAL. A registry row changes only on add, a worker source's
registration or assignment, update, rotate, remove, the retirement when its namespace goes
(`code.repo.remove`, `namespace.delete`, `collection.delete`, the erasure step
`knowledge_sources.retire`) and a user erasure's rewrite of a binding's accountable person
(`write_erased`, the erasure step `knowledge_sources.forget_accountable`), all under the
namespace's lease, and on `loom secrets reseal`. The reseal also takes the
lease, reads the row again under it, leaves one that was erased since its scan, and
writes the rest at version + 1; a crawl approval is resealed in place across its raw
versions, under the namespace's lease. The sync state is a separate row, so a sync never
rewrites the row that holds the credential.

In Postgres mode the registry is the Postgres table of `pg_sources`, one row a name, which
every function here reads and writes in its place. ClickHouse keeps the rows the first
boot copied (`server/knowledge/app/sources_boot.py`), frozen: only the erasure steps, the
owner deletions here and `loom secrets reseal` still reach them. The listings an owner's
deletion or a restore's cleanup works from read both stores: the copy kept each name's
newest row alone, so a frozen row Postgres no longer ties to its owner (an older binding,
a row the copy left as unstorable) is found, deleted and counted like the rest.

A source a build without items can read (`id_list_config` is not None) is written as
that build writes it, `kind`, `config_json` and the credential in `credential_enc`,
with `items_json` beside them. Any other is written with `kind` empty, its kind in
`source_kind` and its credential in `secret_enc`, so that build finds no probe and
no credential for it (docs/architecture/rolling-upgrades.md).

Which documents are a source's: see `SYNC_WORKER_ACTOR`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime
from typing import Any, Literal, NamedTuple, Protocol

from clickhouse_connect.driver.external import ExternalData

from server.core import (
    ch_params,
    governance_journal,
    label_scope,
    leases,
    pg,
    pg_cursors,
    pg_grants,
    pg_registry,
    request_work,
)
from server.core.ch import decision_reads, mutate_org, own_write_reads, sequential_reads
from server.core.datetimes import (
    as_aware_utc,
    iso_utc_ms,
    naive_utc_now_seconds,
    to_naive_utc,
)
from server.core.grant_sql import LIVE_GRANT
from server.core.hashing import hash_text
from server.core.logging_config import log_value
from server.core.naming import not_reserved_sql
from server.core.principals import COLLECTION_PREFIX, PERSONAL_PREFIX
from server.core.repo_base import _CHClient, _default_client
from server.core.tombstone_purge import TOMBSTONE_DAYS
from server.core.ttl_cache import TtlCache
from server.knowledge.domain import access_list, audience_admission, email_thread, rate_budget
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.assigned_source import (
    ASSIGNMENT,
    MAX_STORED_CONFIG_BYTES,
    assigned_prefix,
    copy_source_sql,
    decode_assigned_source,
)
from server.knowledge.domain.audience_admission import AUDIENCE_ADMISSION
from server.knowledge.domain.live_chunks import (
    has_live_chunks_sql,
    live_chunk_keys_sql,
    live_chunk_sql,
)
from server.knowledge.domain.mail_ingest import MAIL_UPLOAD_KEY
from server.knowledge.domain.mcp_worker_source import decode_worker_source
from server.knowledge.domain.recording_copies import LINK_PASSES, SUMMARY_FORMAT
from server.knowledge.domain.restore import RestoreRefused
from server.knowledge.domain.source_bindings import (
    MERGED_KIND,
    NATIVE_ACCOUNT_BINDING,
    SERVED_OR_MIRRORED_SLACK_ROW,
    SERVED_ROW,
    SERVED_WORKER_ROW,
    WIRE_KIND,
    WORKER_ACCOUNT_ROWS,
    WORKER_HISTORY,
    WORKER_RESTORE_ROWS,
    WORKER_UNVERIFIABLE,
    worker_owner_rows,
)
from server.knowledge.domain.source_crawl import Options
from server.knowledge.domain.source_exclusions import STATE_KEY_PREFIX as EXCLUSIONS_PREFIX
from server.knowledge.domain.source_fields import BYTES_KEY, DERIVED_AT_KEY, ITEM_TYPE_KEY
from server.knowledge.domain.source_links import MAX_SLACK_TEAMS
from server.knowledge.domain.sources import (
    ACK_DUE_AT,
    COLLECTION_WIDE_ACK,
    DISCOVER_ORG_WIDE,
    DOCUMENT_MAPS,
    DUPLICATE_REASON,
    GROUP_EVIDENCE,
    MINING_ENABLED_AT,
    MIRRORED_ACCESS,
    NAMESPACE_ACCESS,
    NO_ACCESS_KEY,
    PASSED_STATUSES,
    PAUSED,
    PAUSED_ONLY,
    READS_AS,
    RECHECK_AFTER_S,
    REMOVAL_MARK,
    SOURCE_ACTORS,
    SOURCE_TAG_PREFIX,
    STATE_KEY_PREFIX,
    SYNC_STATE_CONSUMER,
    SYNC_STATE_COPY,
    SYNC_WORKER_ACTOR,
    TENANT_KEY,
    UPSTREAM_RIGHTS,
    KnowledgeSource,
    MappedSource,
    WorkerSourceHistory,
    discovers_org_wide,
    group_evidence_option,
    id_list_config,
    identity_options,
    is_worker_source,
    items_from_config,
    json_object,
    mining_enabled_option,
    object_option,
    options_in,
    org_identity_option,
    paused_option,
    recheck_after,
    retired,
    state_key,
    stored_config,
    stored_items,
    stored_reads_as,
    text_option,
    worker_source_marker,
)
from server.knowledge.domain.unfurl import Sections
from server.knowledge.store import pg_source_retirements, pg_sources, source_retirements
from server.knowledge.store.source_retirements import Retirement
from server.settings import settings

log = logging.getLogger(__name__)

TABLE = "loom.knowledge_sources"
STATE_TABLE = "loom.code_index_state"
# Documents `knowledge.source.inspect` lists, at most.
# not a setting: the op's wire contract (its description says 200)
DOCUMENTS_LIMIT = 200
# Addresses one page of a revision read covers; the read pages by address to the end. A
# page's statements each read at least one granule of every part they touch, the chunks'
# and their side table's too, so a page spans many granules to read near its own rows.
REVISIONS_PAGE = 50_000  # not a setting: a bound on one statement's rows
# Copies one statement of a read that checks pictures reads, at most: the check reads
# each copy's text, which FINAL holds in memory, so a page's copies are read in ranges of
# this many addresses, and a statement's memory stays bounded whatever the page.
PICTURES_PAGE = 10_000  # not a setting: a bound on the text one statement holds
# Which copies a revision read answers: those whose chunks are live (`only`), every copy
# flagged `searchable` (`flag`), or every copy (`ignore`).
Searchable = Literal["only", "flag", "ignore"]
# Liveness of the chunks a statement here reads: those of the namespace it binds as `ns`.
_LIVE_SQL = live_chunk_sql(namespace="ns")

# A registry row without its version: the raw history read tells versions apart by
# what they hold.
_HISTORY_COLUMNS = (
    "org, namespace, name, source_id, kind, source_kind, config_json, items_json, "
    "credential_enc, secret_enc, access, credential_mode, owner_subject, connection_id, "
    "options_json, registrant_subject, approval_enc, crawl_generation, "
    "crawl_customer_id, crawl_credential_hash, worker_subject, "
    "created_by, active, pending_delete, created_at, "
    "updated_at, tier, tier_override"
)
_COLUMNS = f"{_HISTORY_COLUMNS}, version"
# What a read's coverage judges and lists a source by (`coverage_state.source_state`):
# its address, kind and access, whether it is assigned to a worker, an assigned one's
# config, which holds its pause, and a native one's pause, as options that hold it alone
# (`paused_option`). No secret, item or other option is read.
_COVERAGE_COLUMNS = (
    "org, namespace, name, source_id, kind, source_kind, access, credential_mode, "
    "worker_subject, if(credential_mode = 'worker', config_json, '') AS config_json, "
    f"if(JSONExtractRaw(options_json, '{PAUSED}') = 'true', '{PAUSED_ONLY}', '') AS options_json"
)
# What a search's source filter selects a source by, and the live leg judges a name it
# does not hold by (`source_filter.resolve`, `live_search._unlisted`): its address, kind,
# access and owner. No config, secret, item or option is read.
_SELECTION_COLUMNS = (
    "org, namespace, name, source_id, kind, source_kind, access, credential_mode, owner_subject"
)
# What a summary's cut judges a source by (`source_passes.counts_shown`): its address, id,
# kind, access, mode and worker subject. No config, secret, item, option or approval.
_JUDGED_COLUMNS = (
    "org, namespace, name, source_id, kind, source_kind, access, credential_mode, worker_subject"
)
# What a grant's check and the stamp pass read of a source read collection-wide
# (`acknowledged_in`, `collection_wide_page`): its address, kind, mode, worker, options,
# which hold the acknowledgement, and an assigned one's config, which names the reader that
# decides whether it needs one (`exposure.needs_ack`), up to the longest a stored
# assignment holds. No secret or item is read.
_ACKNOWLEDGED_COLUMNS = (
    "org, namespace, name, source_id, kind, source_kind, access, credential_mode, "
    "worker_subject, options_json, active, "
    f"if(credential_mode = 'worker' AND length(config_json) <= {MAX_STORED_CONFIG_BYTES}, "
    "config_json, '') AS config_json"
)
# What a list of sources names each by (`index_sources_of`, `active_with_access`): its
# address, kind and access, whether it is a worker's, and when it was registered. No
# secret, config, item or option is read.
_INDEX_COLUMNS = (
    "org, namespace, name, source_id, kind, source_kind, access, credential_mode, created_at"
)


async def crawl_approval_page(
    after: tuple[str, str, str], *, maximum: int, ch: _CHClient | None = None
) -> list[tuple[str, str, str]]:
    if type(maximum) is not int or maximum <= 0:
        raise ValueError("crawl approval page bound refused")
    if pg.enabled():
        return await pg_sources.crawl_approval_page(after, limit=maximum)
    with own_write_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT DISTINCT org, namespace, name FROM {TABLE} "
            "WHERE (org, namespace, name) > {after:Tuple(String, String, String)} "
            "AND approval_enc != '' ORDER BY org, namespace, name LIMIT {limit:UInt32}",
            params={"after": after, "limit": maximum},
        )
    keys = [(str(row["org"]), str(row["namespace"]), str(row["name"])) for row in rows]
    if len(keys) > maximum or keys != sorted(set(keys)) or any(key <= after for key in keys):
        raise RuntimeError("crawl_approval_page_unverified")
    return keys


async def crawl_approval_values(
    org: str,
    namespace: str,
    name: str,
    *,
    maximum: int,
    ch: _CHClient,
) -> list[dict[str, Any]]:
    if pg.enabled():
        rows = await pg_sources.crawl_approval_values(org, namespace, name, limit=maximum + 1)
        if len(rows) > maximum:
            raise RuntimeError("crawl_approval_history_bound")
        return rows
    rows = await ch.query_all(
        f"SELECT DISTINCT toString(source_id) AS source_id, approval_enc FROM {TABLE} "
        "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String} "
        "AND credential_mode = 'crawl' AND approval_enc != '' LIMIT {limit:UInt32}",
        params={"org": org, "ns": namespace, "name": name, "limit": maximum + 1},
    )
    if len(rows) > maximum:
        raise RuntimeError("crawl_approval_history_bound")
    return rows


async def reseal_crawl_approval(
    org: str,
    namespace: str,
    source_id: str,
    before: str,
    after: str,
    *,
    ch: _CHClient,
) -> None:
    """The approval sealed again under the current key: the same approval, so no field
    changes its effect."""
    await governance_journal.governed_write(
        TABLE,
        (),
        lambda: _reseal_crawl_approval(org, namespace, source_id, before, after, ch=ch),
        fields=("approval_enc",),
    )


async def _reseal_crawl_approval(
    org: str, namespace: str, source_id: str, before: str, after: str, *, ch: _CHClient
) -> None:
    if pg.enabled():
        await pg_sources.reseal_crawl_approval(org, namespace, source_id, before, after)
        return
    where = (
        "org = {org:String} AND namespace = {ns:String} AND source_id = {id:String} "
        "AND credential_mode = 'crawl' AND approval_enc = {old:String}"
    )
    params = {"org": org, "ns": namespace, "id": source_id, "old": before, "new": after}
    await mutate_org(
        [org],
        f"ALTER TABLE loom.knowledge_sources UPDATE approval_enc = {{new:String}} WHERE {where}",
        params=params,
        settings={"mutations_sync": 2},
        client=ch,
    )
    residue = await ch.query_one(f"SELECT count() AS n FROM {TABLE} WHERE {where}", params=params)
    if residue is None or residue["n"]:
        raise RuntimeError("crawl_approval_reseal_residue")


async def crawl_history(
    org: str, *, maximum: int, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """Raw registrations include retired sources and earlier names, not only FINAL rows."""
    if not isinstance(org, str) or not org or type(maximum) is not int or maximum <= 0:
        raise ValueError("crawl history scope refused")
    if pg.enabled():
        rows = await pg_sources.crawl_history(org, limit=maximum + 1)
    else:
        rows = await _crawl_history(org, maximum, ch)
    if len(rows) > maximum or any(
        row["org"] != org or row["credential_mode"] != "crawl" for row in rows
    ):
        raise RestoreRefused("crawl_history_unverified")
    return [_source(row) for row in rows]


async def _crawl_history(org: str, maximum: int, ch: _CHClient | None) -> list[dict[str, Any]]:
    with own_write_reads():
        return await (ch or _default_client()).query_all(
            f"SELECT DISTINCT {_HISTORY_COLUMNS} FROM {TABLE} WHERE org = {{org:String}} "
            "AND credential_mode = 'crawl' "
            "ORDER BY namespace, name, source_id, updated_at LIMIT {limit:UInt32}",
            params={"org": org, "limit": maximum + 1},
        )


async def crawl_orgs(*, maximum: int, ch: _CHClient) -> list[str]:
    """Every org with a crawl registration in raw history, retired ones included."""
    if maximum <= 0:
        raise RestoreRefused("crawl_restore_inventory_unverified")
    if pg.enabled():
        orgs = await pg_sources.crawl_orgs(limit=maximum + 1)
    else:
        with own_write_reads():
            rows = await ch.query_all(
                f"SELECT DISTINCT org FROM {TABLE} WHERE credential_mode = 'crawl' "
                "ORDER BY org LIMIT {limit:UInt32}",
                params={"limit": maximum + 1},
            )
        orgs = [row["org"] for row in rows]
    if (
        len(orgs) > maximum
        or orgs != sorted(set(orgs))
        or any(not isinstance(org, str) or not org or "\0" in org for org in orgs)
    ):
        raise RestoreRefused("crawl_restore_inventory_unverified")
    return orgs


async def invalidate_crawl_approvals(org: str, *, ch: _CHClient) -> None:
    """A restore never reactivates historical delegated source authority: every raw
    crawl version of the org loses its approval and generation. Unjournalled: an offline
    restore's narrowing of the rows it restored, whose retirements it journalled."""
    with governance_journal.ungoverned("an offline restore withdraws restored approvals"):
        await _invalidate_crawl_approvals(org, ch=ch)


async def _invalidate_crawl_approvals(org: str, *, ch: _CHClient) -> None:
    if pg.enabled():
        await pg_sources.invalidate_crawl_approvals(org)
        return
    where = "org = {org:String} AND credential_mode = 'crawl'"
    stale = " AND (active OR approval_enc != '' OR crawl_generation != '')"
    await mutate_org(
        [org],
        "ALTER TABLE loom.knowledge_sources UPDATE "
        f"active = 0, approval_enc = '', crawl_generation = '' WHERE {where}",
        params={"org": org},
        settings={"mutations_sync": 2},
        client=ch,
    )
    residue = await ch.query_one(
        f"SELECT count() AS n FROM {TABLE} WHERE {where}{stale}", params={"org": org}
    )
    if residue is None or residue["n"]:
        raise RuntimeError("crawl_restore_approval_residue")


def _crawl_options(row: dict[str, Any]) -> dict[str, Any]:
    """A crawl row's selectors. `discover_org_wide`, the pause and `group_evidence` share
    the column and are read apart (`discovers_org_wide`, `paused_option`,
    `group_evidence_option`), so the switches are left out here when true and the evidence
    always; any other value of a switch makes the selectors unread."""
    if row.get("credential_mode") != "crawl":
        return {}
    raw = str(row.get("options_json") or "{}")
    try:
        stored = json.loads(raw)
        for flag in (DISCOVER_ORG_WIDE, PAUSED):
            if isinstance(stored, dict) and stored.get(flag) is True:
                del stored[flag]
        if isinstance(stored, dict):
            stored.pop(GROUP_EVIDENCE, None)
        return Options.parse(stored).stored()
    except (ValueError, RecursionError):
        # A retired row holds no selectors: this build's retirement keeps only the
        # discovery switch and the pause, stripped above, and an N-1 one writes the
        # column's default.
        # Crawl authority refuses a source whose options do not parse.
        return {}


def _kind_options(native: dict[str, Any]) -> dict[str, Any]:
    """A native row's kind options as stored, a key this build does not know kept, so a
    later build's options survive this build's rewrite."""
    stored = native.get("kind_options")
    return dict(stored) if isinstance(stored, dict) else {}


# The (option, source id) pairs whose stored value did not read, each logged once an hour:
# every list, turn, card and read plan reads the row again.
_UNREAD_OPTIONS: TtlCache[tuple[str, str], bool] = TtlCache(
    3600.0, name="knowledge.unread_source_options", maxsize=1024
)


def _unread_option(row: dict[str, Any], option: str, consequence: str) -> None:
    """Log that `row`'s stored `option` does not read, and what that leaves, once an hour
    per source; never the value."""
    key = (option, str(row.get("source_id") or ""))
    if key not in _UNREAD_OPTIONS:
        _UNREAD_OPTIONS.put(key, True)
        log.warning(
            "knowledge source %s/%s: its stored %s does not read; %s",
            log_value(str(row.get("namespace") or "")),
            log_value(str(row.get("name") or "")),
            option,
            consequence,
        )


def _rate_budget(row: dict[str, Any], native: dict[str, Any]) -> dict[str, Any]:
    """A native row's declared rate as stored; one that does not read back is none, so no
    draw runs at a rate nobody declared, and inspect answers none."""
    found = rate_budget.parsed(native.get("rate_budget"))
    if found is None:
        _unread_option(row, "rate_budget", "none applies")
    return found or {}


def _source(row: dict[str, Any]) -> KnowledgeSource:
    created = row.get("created_at")
    updated = row.get("updated_at")
    legacy_kind = str(row.get("kind") or "")
    source_kind = str(row.get("source_kind") or "")
    kind = source_kind or legacy_kind
    mode = str(row.get("credential_mode") or "shared")
    raw_config = str(row.get("config_json") or "")
    raw_items = str(row.get("items_json") or "")
    # The raw columns, as WORKER_HISTORY tests them: the merged kind can hide a legacy mark.
    history: WorkerSourceHistory | None = None
    if worker_source_marker(source_kind, legacy_kind, mode):
        # Config and items stay empty; the raw bytes go into `WorkerSourceHistory`.
        config, items = {}, []
        options = str(row.get("options_json") or "")
        history = WorkerSourceHistory(legacy_kind, source_kind, raw_config, raw_items, options)
    else:
        legacy_config = json_object(raw_config)
        config = options_in(kind, legacy_config)
        # A row an older build wrote holds its items in its config alone.
        items = stored_items(raw_items) or items_from_config(kind, legacy_config)
    # Parsed once: the discovery switch and the mapping are read from a worker row's too.
    stored = json_object(str(row.get("options_json") or ""))
    native = stored if history is None else {}
    # A mapping that does not read back maps nothing, so no bot reads through it.
    mapping = stored_reads_as(stored)
    if mapping is None:
        _unread_option(row, READS_AS, "it maps nothing")
    identity_stream, identity_kind = identity_options(stored)
    # Enrolments that do not read back enrol no bot.
    enrolments = audience_admission.parse(stored.get(AUDIENCE_ADMISSION))
    if enrolments is None:
        _unread_option(row, AUDIENCE_ADMISSION, "it enrols no bot")
    return KnowledgeSource(
        org=str(row.get("org") or ""),
        namespace=str(row.get("namespace") or ""),
        name=str(row.get("name") or ""),
        kind=kind,
        source_id=str(row.get("source_id") or ""),
        config=config,
        items=items,
        worker_history=history,
        credential_enc=str(row.get("credential_enc") or ""),
        secret_enc=str(row.get("secret_enc") or ""),
        access=str(row.get("access") or NAMESPACE_ACCESS),
        credential_mode=mode,
        owner_subject=str(row.get("owner_subject") or ""),
        connection_id=str(row.get("connection_id") or ""),
        # A worker row's options are another build's bytes, kept only in its history.
        crawl_options={} if history is not None else _crawl_options(row),
        registrant_subject=str(row.get("registrant_subject") or ""),
        approval_enc=str(row.get("approval_enc") or ""),
        crawl_generation=str(row.get("crawl_generation") or ""),
        crawl_customer_id=str(row.get("crawl_customer_id") or ""),
        crawl_credential_hash=str(row.get("crawl_credential_hash") or ""),
        worker_subject=str(row.get("worker_subject") or ""),
        # Off only where a native row's options say so: a row without the key mines.
        mine_decisions=native.get("mine_decisions") is not False,
        mining_enabled_at=mining_enabled_option(native),
        repo=str(native.get("repo") or ""),
        kind_options=_kind_options(native),
        rate_budget=_rate_budget(row, native),
        # Every mode keeps it in the same column, a worker row in its history bytes.
        discover_org_wide=discovers_org_wide(stored),
        reads_as=mapping or {},
        reads_as_unread=mapping is None,
        recheck_after_s=recheck_after(native),
        tenant_key=text_option(native, TENANT_KEY),
        duplicate_reason=text_option(native, DUPLICATE_REASON),
        # Every mode keeps them in the same column, a worker row in its history bytes.
        collection_wide_ack=object_option(stored, COLLECTION_WIDE_ACK),
        upstream_rights=object_option(stored, UPSTREAM_RIGHTS),
        ack_due_at=text_option(stored, ACK_DUE_AT),
        # A native row's alone: a worker row keeps its pause in its registration bytes.
        paused=paused_option(native),
        # Only a source assigned to a worker runs identity turns, so only its row sets them.
        identity_stream=identity_stream and mode == "worker",
        identity_kind=identity_kind,
        # Only a source assigned to a worker is designated its org's identity source.
        org_identity=org_identity_option(stored) and mode == "worker",
        group_evidence=group_evidence_option(stored),
        # Every mode keeps it in the same column, a worker row in its history bytes.
        audience_admission=enrolments or (),
        audience_admission_unread=enrolments is None,
        created_by=str(row.get("created_by") or ""),
        active=bool(row.get("active")),
        pending_delete=bool(row.get("pending_delete")),
        created_at=created if isinstance(created, datetime) else None,
        updated_at=updated if isinstance(updated, datetime) else None,
        version=int(row.get("version") or 0),
        tier=str(row.get("tier") or ""),
        tier_override=str(row.get("tier_override") or ""),
    )


async def list_sources(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """The namespace's active sources, by name."""
    if pg.enabled():
        return [_source(r) for r in await pg_sources.in_namespaces(org, [namespace], active=True)]
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND active "
        "ORDER BY name",
        params={"org": org, "ns": namespace},
    )
    return [_source(r) for r in rows]


async def reads_through(
    org: str, namespace: str, connection_ids: list[str], *, ch: _CHClient | None = None
) -> bool:
    """Whether an active source of the namespace reads through one of the connections."""
    if not connection_ids:
        return False
    if pg.enabled():
        return await pg_sources.reads_through(org, namespace, connection_ids)
    row = await (ch or _default_client()).query_one(
        f"SELECT 1 AS present FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND active "
        "AND connection_id IN {ids:Array(String)} LIMIT 1",
        params={"org": org, "ns": namespace, "ids": connection_ids},
    )
    return row is not None


async def sources_in(
    org: str, namespaces: list[str], *, ch: _CHClient | None = None
) -> list[tuple[str, str]]:
    """Every `(namespace, name)`, active or not, of `namespaces` the registry holds, sorted."""
    if not namespaces:
        return []
    if pg.enabled():
        return await pg_sources.names_in(org, namespaces)
    rows = await (ch or _default_client()).query_all(
        f"SELECT namespace, name FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace IN {names:Array(String)} "
        "ORDER BY namespace, name",
        params={"org": org, "names": namespaces},
    )
    return [(str(r["namespace"]), str(r["name"])) for r in rows]


async def names_by_id(
    org: str, source_ids: list[str], *, ch: _CHClient | None = None
) -> list[tuple[str, str, str]]:
    """`(source_id, namespace, name)` of each of `source_ids` the registry holds, active
    or not, as the latest row of its name records it. One statement, the ids bound in as
    many parameters as they need, each within one form field (`ch_params.one_of`)."""
    if not source_ids:
        return []
    if pg.enabled():
        return await pg_sources.names_by_id(org, source_ids)
    ids, bound = ch_params.one_of("toString(source_id)", source_ids, "ids")
    rows = await (ch or _default_client()).query_all(
        f"SELECT toString(source_id) AS source_id, namespace, name FROM {TABLE} FINAL "
        f"WHERE org = {{org:String}} AND {ids}",
        params={"org": org, **bound},
    )
    return [(str(r["source_id"]), str(r["namespace"]), str(r["name"])) for r in rows]


async def registered_source_ids(
    org: str, namespace: str, kind: str, *, limit: int, ch: _CHClient | None = None
) -> list[str]:
    """The id of each source the registry holds for the namespace, active or retired and
    whatever its access now: of `kind`, no worker source among them, or of every kind when
    `kind` is '', sorted, `limit` at most. A native source's copy in a mirror is stored at
    its item's address followed by its source's id (`mirror_uri`); a worker's is stored at
    an address the server builds (`assigned_source.copy_uri`), never at a link's. On
    ClickHouse every version row is read, not FINAL's latest alone, so the earlier
    registration of a name added again counts until a merge folds it; under Postgres one
    row a name holds the newest; and a registration an owner's erasure deleted is in
    neither. One statement on the registry's sorting-key prefix (org, namespace)."""
    if pg.enabled():
        return await pg_sources.registered_source_ids(org, namespace, kind, limit=limit)
    params: dict[str, Any] = {"org": org, "ns": namespace, "lim": limit}
    of_kind = ""
    if kind:
        of_kind = f" AND {MERGED_KIND} = {{kind:String}} AND NOT {WORKER_HISTORY}"
        params["kind"] = kind
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT toString(source_id) AS source_id FROM {TABLE} "
        f"WHERE org = {{org:String}} AND namespace = {{ns:String}}{of_kind} "
        "ORDER BY source_id LIMIT {lim:UInt32}",
        params=params,
    )
    return [str(r["source_id"]) for r in rows]


async def reads_as_rows(
    org: str,
    labels: Sequence[str],
    *,
    hidden: Sequence[str],
    scope: str,
    scope_params: dict[str, Any],
    limit: int,
    with_principals: bool,
    ch: _CHClient | None = None,
) -> list[MappedSource]:
    """The org's active sources whose `reads_as` mapping names one of `labels`, by
    namespace and name, `limit` at most, each with its id and the labels its mapping names,
    read back as label names alone, which is all a listing of the labels needs; and
    `with_principals`, its whole mapping as a reader takes it. No other column is read. No
    row of a namespace in `hidden`, nor of a collection `scope` leaves out
    (`collection_clause`'s fragment and its `scope_params`; "" for every collection), is
    read, so none decides the limit. No label reads nothing."""
    if not labels:
        return []
    if pg.enabled():
        return await pg_sources.reads_as_rows(
            org,
            labels,
            hidden=hidden,
            readable=_pg_readable(scope, scope_params),
            limit=limit,
            with_principals=with_principals,
        )
    not_hidden, bound = ch_params.none_of("namespace", hidden, "map_hidden")
    keys = f"JSONExtractKeys(options_json, '{READS_AS}')"
    mapping = f", JSONExtractRaw(options_json, '{READS_AS}') AS mapping" if with_principals else ""
    rows = await (ch or _default_client()).query_all(
        f"SELECT namespace, name, source_id, {keys} AS labels{mapping} FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND active AND NOT pending_delete "
        f"AND hasAny({keys}, {{labels:Array(String)}}) AND {not_hidden}{scope} "
        "ORDER BY namespace, name LIMIT {limit:UInt32}",
        params={**scope_params, "org": org, "labels": list(labels), **bound, "limit": limit},
    )
    return [
        MappedSource(
            str(r["namespace"]),
            str(r["name"]),
            str(r["source_id"]),
            tuple(r["labels"]),
            (stored_reads_as({READS_AS: json_object(str(r["mapping"]))}) or {})
            if with_principals
            else {},
        )
        for r in rows
    ]


async def source_kinds(
    org: str,
    names: Sequence[tuple[str, str]],
    ids: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> list[tuple[str, str, str, str]]:
    """`(namespace, name, source_id, kind)` of each registration, active or not, that one
    of `names` (`(namespace, name)`) or of `ids` names, as its latest row records it
    (`MERGED_KIND`: `kind` alone is '' for most sources); one statement."""
    if not names and not ids:
        return []
    if pg.enabled():
        return await pg_sources.kinds_of(org, names, ids)
    rows = await (ch or _default_client()).query_all(
        f"SELECT namespace, name, toString(source_id) AS source_id, {MERGED_KIND} AS merged_kind "
        f"FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND ((namespace, name) IN {names:Array(Tuple(String, String))} "
        "OR toString(source_id) IN {ids:Array(String)})",
        params={"org": org, "names": [tuple(n) for n in names], "ids": list(ids)},
    )
    return [
        (str(r["namespace"]), str(r["name"]), str(r["source_id"]), str(r["merged_kind"]))
        for r in rows
    ]


async def latest_by_id(
    org: str, source_ids: Sequence[str], *, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """The latest row of each name that holds one of `source_ids`, active or not, by
    namespace and name: an id whose name was assigned again since is absent. One
    statement, the ids bound as `names_by_id` binds them."""
    if not source_ids:
        return []
    if pg.enabled():
        return [_source(r) for r in await pg_sources.by_ids(org, source_ids)]
    ids, bound = ch_params.one_of("toString(source_id)", source_ids, "ids")
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE org = {{org:String}} AND {ids} "
        "ORDER BY namespace, name",
        params={"org": org, **bound},
    )
    return [_source(r) for r in rows]


async def registered_in(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """The latest row of each name `namespaces` hold, active or not, by namespace and name,
    with only `_JUDGED_COLUMNS`: its config, secrets, items and options are left empty. An
    id whose name was assigned again since is absent, as `latest_by_id` has it. One
    statement on the registry's sorting-key prefix (org, namespace), whose namespaces bind
    in parameters that each fit one form field (`ch_params.one_of`), sent for no namespace
    too, so a caller that must fail while the registry cannot be read does whatever it
    asks for."""
    if pg.enabled():
        return [_source(r) for r in await pg_sources.judged_rows(org, namespaces)]
    within, bound = ch_params.one_of("namespace", namespaces, "names")
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_JUDGED_COLUMNS} FROM {TABLE} FINAL "
        f"WHERE org = {{org:String}} AND {within} ORDER BY namespace, name",
        params={"org": org, **bound},
    )
    return [_source(r) for r in rows]


async def judged_by_id(
    org: str, source_ids: Sequence[str], *, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """`latest_by_id` with only `_JUDGED_COLUMNS`, as `registered_in` reads them: the
    latest row of each name that holds one of `source_ids`; one statement."""
    if not source_ids:
        return []
    if pg.enabled():
        return [_source(r) for r in await pg_sources.judged_by_ids(org, source_ids)]
    ids, bound = ch_params.one_of("toString(source_id)", source_ids, "ids")
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_JUDGED_COLUMNS} FROM {TABLE} FINAL WHERE org = {{org:String}} AND {ids} "
        "ORDER BY namespace, name",
        params={"org": org, **bound},
    )
    return [_source(r) for r in rows]


async def active_sources_in(
    org: str, namespaces: list[str], *, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """The active sources of `namespaces`, by namespace and name."""
    if not namespaces:
        return []
    if pg.enabled():
        return [_source(r) for r in await pg_sources.in_namespaces(org, namespaces, active=True)]
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace IN {names:Array(String)} AND active "
        "ORDER BY namespace, name",
        params={"org": org, "names": namespaces},
    )
    return [_source(r) for r in rows]


async def acknowledged_in(
    org: str, namespaces: list[str], *, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """The active sources of `namespaces` read collection-wide whose options hold a
    collection-wide acknowledgement, by namespace and name, with only
    `_ACKNOWLEDGED_COLUMNS`: their secrets and items are left empty. A grant's
    check reads them to count readers; a write reads the source again under its lease."""
    if not namespaces:
        return []
    if pg.enabled():
        return [_source(r) for r in await pg_sources.acknowledged_in(org, namespaces)]
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_ACKNOWLEDGED_COLUMNS} FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace IN {names:Array(String)} AND active "
        f"AND access = '{NAMESPACE_ACCESS}' AND JSONHas(options_json, '{COLLECTION_WIDE_ACK}') "
        "ORDER BY namespace, name",
        params={"org": org, "names": namespaces},
    )
    return [_source(r) for r in rows]


# A row whose stored options hold a due stamp: a native row's own options, or a worker
# row's history options, the same column.
_HOLDS_DUE = f"JSONHas(options_json, '{ACK_DUE_AT}')"
# The (org, namespace, name) before every source: `collection_wide_page` from the start.
PAGE_START: tuple[str, str, str] = ("", "", "")


async def collection_wide_page(
    *, stamped: bool, after: tuple[str, str, str], limit: int, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """Every org's active sources read collection-wide whose options hold a due stamp
    (`stamped`) or hold none, by (org, namespace, name) after `after`, at most `limit`,
    with only `_ACKNOWLEDGED_COLUMNS`: their secrets and items are left empty. The
    acknowledgement's stamp pass reads them; its write reads each source again under its
    lease."""
    if pg.enabled():
        found = await pg_sources.collection_wide_page(stamped=stamped, after=after, limit=limit)
        return [_source(r) for r in found]
    org, namespace, name = after
    held = _HOLDS_DUE if stamped else f"NOT {_HOLDS_DUE}"
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_ACKNOWLEDGED_COLUMNS} FROM {TABLE} FINAL "
        f"WHERE active AND access = '{NAMESPACE_ACCESS}' AND {held} "
        "AND (org, namespace, name) > ({org:String}, {ns:String}, {name:String}) "
        "ORDER BY org, namespace, name LIMIT {limit:UInt32}",
        params={"org": org, "ns": namespace, "name": name, "limit": limit},
    )
    return [_source(r) for r in rows]


async def ack_due_in(
    org: str, namespaces: list[str], *, limit: int, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """The active sources of `namespaces` read collection-wide whose options hold a due
    stamp, by namespace and name, `limit` at most, with only `_ACKNOWLEDGED_COLUMNS`. One
    statement for the names one parameter carries (`ch_params`), and one more for each
    further such list."""
    if not namespaces:
        return []
    if pg.enabled():
        return [_source(r) for r in await pg_sources.ack_due_in(org, namespaces, limit=limit)]
    client = ch or _default_client()
    rows: list[dict[str, Any]] = []
    for names in ch_params.chunks(namespaces):
        rows += await client.query_all(
            f"SELECT {_ACKNOWLEDGED_COLUMNS} FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace IN {names:Array(String)} AND active "
            f"AND access = '{NAMESPACE_ACCESS}' AND {_HOLDS_DUE} "
            "ORDER BY namespace, name LIMIT {limit:UInt32}",
            params={"org": org, "names": names, "limit": limit - len(rows)},
        )
        if len(rows) >= limit:
            break
    return [_source(r) for r in rows]


class Declaration(NamedTuple):
    """A declaration of a source's upstream rights whose maker is looked up: the source's
    name, the value it states and the span the time of the audit row that stored it falls
    in."""

    name: str
    value: str
    since: datetime
    until: datetime


def _millis(at: datetime) -> int:
    """`at` in milliseconds since the epoch, as `fromUnixTimestamp64Milli` takes it."""
    return int(as_aware_utc(at).timestamp() * 1000)


async def declarers(
    org: str,
    namespace: str,
    wanted: Collection[Declaration],
    *,
    events: Collection[str],
    ch: _CHClient | None = None,
) -> dict[str, str]:
    """For each of `wanted`, one a source, by source name: the actor of the first audit
    row of `namespace` of a call `events` names that declared its value for its source
    between its `since` and its `until`; a source with no such row is left out. One
    statement over the audit log's `(org, namespace, event_type, ts)` key, its months
    from the earliest `since` to the latest `until`, grouped by source, so a source whose
    declaration is sent again on every call crowds out no other."""
    if not wanted:
        return {}
    ordered = sorted(wanted)
    froms = [_millis(d.since) for d in ordered]
    untils = [_millis(d.until) for d in ordered]
    rows = await (ch or _default_client()).query_all(
        "SELECT JSONExtractString(subject, 'name') AS source_name, "
        "argMin(actor, ts) AS declarer "
        "FROM loom.audit_log "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND event_type IN {events:Array(String)} "
        "AND ts BETWEEN fromUnixTimestamp64Milli({since:Int64}) "
        "AND fromUnixTimestamp64Milli({until:Int64}) "
        "AND (source_name, JSONExtractString(subject, 'upstream_rights')) "
        "IN {wanted:Array(Tuple(String, String))} "
        # Each source within its own declaration's span.
        "AND ts BETWEEN fromUnixTimestamp64Milli(arrayElement({froms:Array(Int64)}, "
        "indexOf({names:Array(String)}, source_name))) "
        "AND fromUnixTimestamp64Milli(arrayElement({untils:Array(Int64)}, "
        "indexOf({names:Array(String)}, source_name))) "
        "GROUP BY source_name",
        params={
            "org": org,
            "ns": namespace,
            "events": sorted(events),
            "since": min(froms),
            "until": max(untils),
            "wanted": [(d.name, d.value) for d in ordered],
            "names": [d.name for d in ordered],
            "froms": froms,
            "untils": untils,
        },
    )
    return {str(r["source_name"]): str(r["declarer"]) for r in rows}


async def active_with_access(
    org: str, access: str, *, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """The org's active sources stored with `access`, by namespace and name, with only
    `_INDEX_COLUMNS`: their secrets, config, items and options are left empty. One
    statement over the table key's `org` prefix."""
    if pg.enabled():
        return [_source(r) for r in await pg_sources.with_access(org, access)]
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_INDEX_COLUMNS} FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND active AND access = {access:String} "
        "ORDER BY namespace, name",
        params={"org": org, "access": access},
    )
    return [_source(r) for r in rows]


async def index_sources_of(org: str, *, ch: _CHClient | None = None) -> list[KnowledgeSource]:
    """Every active source of the org, by namespace and name, with only what the
    extractors' serving index lists them by (`_INDEX_COLUMNS`): their secrets, config,
    items and options are left empty. One statement over the table key's `org` prefix."""
    if pg.enabled():
        return [_source(r) for r in await pg_sources.index_rows(org)]
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_INDEX_COLUMNS} FROM {TABLE} FINAL WHERE org = {{org:String}} AND active "
        "ORDER BY namespace, name",
        params={"org": org},
    )
    return [_source(r) for r in rows]


async def coverage_sources_in(
    org: str, namespaces: list[str], *, limit: int, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """The active sources of `namespaces`, by namespace and name, `limit` at most, with
    only what a read's coverage judges and lists them by (`_COVERAGE_COLUMNS`): their
    secrets and items are left empty, and their options hold a pause alone. One
    statement for the names one parameter carries (`ch_params`), and one more for each
    further such list."""
    if pg.enabled():
        found = await pg_sources.coverage_rows(org, namespaces, limit=limit)
        return [_source(r) for r in found]
    client = ch or _default_client()
    rows: list[dict[str, Any]] = []
    for names in ch_params.chunks(namespaces):
        rows += await client.query_all(
            f"SELECT {_COVERAGE_COLUMNS} FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace IN {names:Array(String)} AND active "
            "ORDER BY namespace, name LIMIT {limit:UInt32}",
            params={"org": org, "names": names, "limit": limit - len(rows)},
        )
        if len(rows) >= limit:
            break
    return [_source(r) for r in rows]


async def selectable_sources_in(
    org: str,
    namespaces: Sequence[str],
    *,
    names: Sequence[str] = (),
    kinds: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> list[KnowledgeSource]:
    """The active sources of `namespaces` named in `names` and of a kind in `kinds`, an
    empty list not filtering, by namespace and name, with only what a search's source
    filter selects them by (`_SELECTION_COLUMNS`): their config, secrets, items and
    options are left empty. One statement, whose lists bind in parameters that each fit
    one form field (`ch_params.one_of`), however many namespaces the caller reads."""
    if not namespaces:
        return []
    if pg.enabled():
        found = await pg_sources.selection_rows(org, namespaces, names=names, kinds=kinds)
        return [_source(r) for r in found]
    within, bound = ch_params.one_of("namespace", namespaces, "names")
    for column, values, param in (("name", names, "named"), (MERGED_KIND, kinds, "kinds")):
        if values:
            term, more = ch_params.one_of(column, values, param)
            within, bound = f"{within} AND {term}", {**bound, **more}
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_SELECTION_COLUMNS} FROM {TABLE} FINAL "
        f"WHERE org = {{org:String}} AND {within} AND active ORDER BY namespace, name",
        params={"org": org, **bound},
    )
    return [_source(r) for r in rows]


async def active_names_in(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> list[str]:
    """The names of the active sources of `namespaces`, sorted, each once: what a source
    filter ranks the names close to one it refuses among. The namespaces bind as
    `selectable_sources_in` binds them."""
    if not namespaces:
        return []
    if pg.enabled():
        return await pg_sources.active_names_in(org, namespaces)
    within, bound = ch_params.one_of("namespace", namespaces, "names")
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT name FROM {TABLE} FINAL "
        f"WHERE org = {{org:String}} AND {within} AND active ORDER BY name",
        params={"org": org, **bound},
    )
    return [str(r["name"]) for r in rows]


async def collection_sources(
    org: str, *, hidden: list[str], limit: int, ch: _CHClient | None = None
) -> list[tuple[str, str, str]]:
    """`(namespace, name, kind)` of at most `limit` active sources of the org's collections,
    personal ones and the `hidden` names aside, in `(namespace, name)` order. The kind is
    the one `knowledge.source.list` answers: `mcp` for a worker row."""
    if pg.enabled():
        rows = await pg_sources.collection_sources(
            org, collection=COLLECTION_PREFIX, personal=PERSONAL_PREFIX, hidden=hidden, limit=limit
        )
    else:
        rows = await _collection_sources(org, hidden, limit, ch)
    out = []
    for row in rows:
        legacy_kind, source_kind = str(row["kind"] or ""), str(row["source_kind"] or "")
        worker = worker_source_marker(source_kind, legacy_kind, str(row["credential_mode"] or ""))
        kind = "mcp" if worker else source_kind or legacy_kind
        out.append((str(row["namespace"]), str(row["name"]), kind))
    return out


async def _collection_sources(
    org: str, hidden: list[str], limit: int, ch: _CHClient | None
) -> list[dict[str, Any]]:
    not_hidden, bound = ch_params.none_of("namespace", hidden, "hidden")
    return await (ch or _default_client()).query_all(
        f"SELECT namespace, name, kind, source_kind, credential_mode FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND startsWith(namespace, {collection:String}) "
        "AND NOT startsWith(namespace, {personal:String}) AND active "
        f"AND {not_hidden} "
        "ORDER BY namespace, name LIMIT {lim:UInt32}",
        params={
            "org": org,
            "collection": COLLECTION_PREFIX,
            "personal": PERSONAL_PREFIX,
            **bound,
            "lim": limit,
        },
    )


async def connected_sources(
    org: str, subject: str, *, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """Every native connected source the subject owns, including inactive rows whose
    cleanup may still be owed; worker-marked rows are left out."""
    if pg.enabled():
        limit = settings.knowledge_connected_registry_scan_limit
        rows = await pg_sources.connected_sources(org, subject, limit=limit + 1)
        if len(rows) > limit:
            raise RuntimeError("connected_source_owner_bound")
        return [_source(row) for row in rows]
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE org = {{org:String}} "
        "AND credential_mode = 'connected' AND owner_subject = {subject:String} "
        f"AND NOT {WORKER_HISTORY} ORDER BY namespace, name LIMIT {{limit:UInt64}}",
        params={
            "org": org,
            "subject": subject,
            "limit": settings.knowledge_connected_registry_scan_limit + 1,
        },
    )
    if len(rows) > settings.knowledge_connected_registry_scan_limit:
        raise RuntimeError("connected_source_owner_bound")
    return [_source(dict(row)) for row in rows]


async def all_active_sources(*, ch: _CHClient | None = None) -> list[KnowledgeSource]:
    """Every active source of every org, in (org, namespace, name) order: the sync
    worker's work list."""
    return await active_sources_of(None, ch=ch)


async def active_sources_of(
    org: str | None,
    *,
    named: Collection[tuple[str, str]] | None = None,
    ch: _CHClient | None = None,
) -> list[KnowledgeSource]:
    """The active sources of one org (read on the sort prefix `org`), or of every org with
    None, in (org, namespace, name) order; with `named`, only those (namespace, name)
    sources."""
    if named is not None and not named:
        return []
    pairs = sorted(named or ())
    where = ["active"]
    if pg.enabled():
        args: list[Any] = []
        if org is not None:
            args.append(org)
            where.append(f"org = ${len(args)}")
        if named is not None:
            args += [[ns for ns, _ in pairs], [name for _, name in pairs]]
            where.append(
                f"(namespace, name) IN (SELECT * FROM unnest(${len(args) - 1}::text[], "
                f"${len(args)}::text[]))"
            )
        return [_source(r) for r in await pg_sources.rows(" AND ".join(where), *args)]
    params: dict[str, Any] = {}
    if org is not None:
        where.append("org = {org:String}")
        params["org"] = org
    if named is not None:
        where.append("(namespace, name) IN {named:Array(Tuple(String, String))}")
        params["named"] = pairs
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE {' AND '.join(where)} "
        "ORDER BY org, namespace, name",
        params=params,
    )
    return [_source(r) for r in rows]


async def shared_sources_of(
    org: str, kinds: Sequence[str], *, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """The org's active sources of a kind in `kinds` (by `_source`'s merged kind) that hold
    their own credential, by namespace and name: the registrations an upstream tenant may
    hold (`source_covering.central`). One statement over the table key's `org` prefix."""
    if not kinds:
        return []
    if pg.enabled():
        found = await pg_sources.rows(
            "org = $1 AND active AND credential_mode = 'shared' "
            f"AND {MERGED_KIND} = ANY($2::text[])",
            org,
            list(kinds),
        )
    else:
        found = await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE org = {{org:String}} AND active "
            f"AND credential_mode = 'shared' AND {MERGED_KIND} IN {{kinds:Array(String)}} "
            "ORDER BY namespace, name",
            params={"org": org, "kinds": list(kinds)},
        )
    return [src for r in found if (src := _source(r)).kind in kinds]


async def pending_delete_sources(*, ch: _CHClient | None = None) -> list[KnowledgeSource]:
    """Removed sources whose documents an admin asked to retire."""
    if pg.enabled():
        return [_source(r) for r in await pg_sources.rows("NOT active AND pending_delete")]
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE NOT active AND pending_delete "
        "ORDER BY org, namespace, name"
    )
    return [_source(r) for r in rows]


# The rows whose stored options designate an org identity source (`org_identity_option`):
# assigned rows only, whose options are JSON this build wrote.
_ORG_IDENTITY_CH = (
    "credential_mode = 'worker' AND JSONExtractRaw(options_json, 'org_identity') = 'true'"
)
_ORG_IDENTITY_PG = (
    "credential_mode = 'worker' AND COALESCE(CASE WHEN pg_input_is_valid(options_json, 'jsonb') "
    "THEN (options_json::jsonb -> 'org_identity') = 'true'::jsonb END, false)"
)


async def org_identity_sources(
    org: str, *, limit: int, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """The org's active rows designated its identity source, at most `limit`, read past
    every write another replica committed: a decision statement, since the answer decides
    whose turns write the org's evidence."""
    if pg.enabled():
        if pg.unstorable(org):
            return []
        found = await pg_sources.rows(
            f"org = $1 AND active AND {_ORG_IDENTITY_PG}", org, limit=limit
        )
        return [_source(r) for r in found]
    with sequential_reads(), decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE org = {{org:String}} AND active "
            f"AND {_ORG_IDENTITY_CH} ORDER BY namespace, name LIMIT {{limit:UInt32}}",
            params={"org": org, "limit": limit},
        )
    return [_source(r) for r in rows]


async def designated_sources(
    *, after: tuple[str, str, str], limit: int, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """Active rows designated their org's identity source, in every org, by (org,
    namespace, name) after `after`, at most `limit`."""
    if pg.enabled():
        found = await pg_sources.rows(
            f"active AND {_ORG_IDENTITY_PG} AND (org, namespace, name) > ($1, $2, $3)",
            *after,
            limit=limit,
        )
        return [_source(r) for r in found]
    org, namespace, name = after
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE active AND {_ORG_IDENTITY_CH} "
            "AND (org, namespace, name) > ({org:String}, {ns:String}, {name:String}) "
            "ORDER BY org, namespace, name LIMIT {limit:UInt32}",
            params={"org": org, "ns": namespace, "name": name, "limit": limit},
        )
    return [_source(r) for r in rows]


async def retired_org_identity_sources(
    *, limit: int, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """Inactive rows that still designate an org identity source, by org, at most `limit`:
    a removed designated source whose evidence the retirement worker has yet to retire.
    A decision statement."""
    if pg.enabled():
        found = await pg_sources.rows(f"NOT active AND {_ORG_IDENTITY_PG}", limit=limit)
        return [_source(r) for r in found]
    with sequential_reads(), decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE NOT active AND {_ORG_IDENTITY_CH} "
            "ORDER BY org, namespace, name LIMIT {limit:UInt32}",
            params={"limit": limit},
        )
    return [_source(r) for r in rows]


async def retired_since(after: datetime, *, ch: _CHClient | None = None) -> list[KnowledgeSource]:
    """The retired sources whose inactive row was written at or after `after`, in no set
    order: the caller orders them by their removals. A name added again since has an
    active row and is left out. A decision statement: it chooses which removed sources
    the governance pass retracts."""
    if pg.enabled():
        return [_source(r) for r in await pg_sources.rows("NOT active AND updated_at >= $1", after)]
    with decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE NOT active "
            "AND updated_at >= {after:DateTime}",
            params={"after": to_naive_utc(after)},
        )
    return [_source(r) for r in rows]


async def removed_sources(
    kinds: Sequence[str], *, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """The removed sources of a kind in `kinds`: each name whose latest row is inactive,
    by its kind as `_source` merges it from the two kind columns, in (org, namespace, name)
    order. One statement over the registry. A decision statement: it picks which removed
    sources the rolling leg sweeps."""
    if not kinds:
        return []
    if pg.enabled():
        found = await pg_sources.removed_of_kinds(kinds)
    else:
        with decision_reads():
            found = await (ch or _default_client()).query_all(
                f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
                f"WHERE NOT active AND {MERGED_KIND} IN {{kinds:Array(String)}} "
                "ORDER BY org, namespace, name",
                params={"kinds": list(kinds)},
            )
    return [src for r in found if (src := _source(r)).kind in kinds]


async def inactive_namespaces(
    pairs: list[tuple[str, str]], *, ch: _CHClient | None = None
) -> set[tuple[str, str]]:
    """The (org, namespace) pairs among `pairs` whose directory row is inactive."""
    if not pairs:
        return set()
    if pg.enabled():
        rows = await pg_registry.keyed(("org", "namespace"), pairs, "NOT active")
    else:
        rows = await (ch or _default_client()).query_all(
            "SELECT org, namespace FROM loom.namespaces FINAL "
            "WHERE (org, namespace) IN {keys:Array(Tuple(String, String))} AND active = false",
            params={"keys": pairs},
        )
    return {(str(r["org"]), str(r["namespace"])) for r in rows}


class DirectoryRow(NamedTuple):
    """What a source's refusal reads of a namespace's directory row."""

    inactive: bool
    # Self-signup and agent sign-up write the namespace itself as its owner.
    claimed_at_signup: bool


async def directory_row(org: str, namespace: str, *, ch: _CHClient | None = None) -> DirectoryRow:
    """The namespace's directory row as a source's refusal reads it; no row is neither."""
    if pg.enabled():
        row = await pg_registry.row(org, namespace, ("active", "owner_email"))
        claimed = row is not None and row["owner_email"] == namespace
    else:
        row = await (ch or _default_client()).query_one(
            "SELECT active, owner_email = namespace AS claimed FROM loom.namespaces FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} LIMIT 1",
            params={"org": org, "ns": namespace},
        )
        claimed = row is not None and bool(row["claimed"])
    if row is None:
        return DirectoryRow(inactive=False, claimed_at_signup=False)
    active = bool(row["active"])
    return DirectoryRow(inactive=not active, claimed_at_signup=active and claimed)


async def get_source(
    org: str, namespace: str, name: str, *, ch: _CHClient | None = None
) -> KnowledgeSource | None:
    """The active source of that name, or None."""
    if pg.enabled():
        found = await pg_sources.by_key(org, namespace, name, active=True)
        return _source(found) if found else None
    row = await (ch or _default_client()).query_one(
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String} "
        "AND active LIMIT 1",
        params={"org": org, "ns": namespace, "name": name},
    )
    return _source(row) if row else None


async def latest_source(
    org: str, namespace: str, name: str, *, ch: _CHClient | None = None
) -> KnowledgeSource | None:
    """The latest row of that name, active or not, or None."""
    if pg.enabled():
        found = await pg_sources.by_key(org, namespace, name, active=False)
        return _source(found) if found else None
    row = await (ch or _default_client()).query_one(
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String} "
        "LIMIT 1",
        params={"org": org, "ns": namespace, "name": name},
    )
    return _source(row) if row else None


async def active_count(
    org: str,
    namespace: str,
    *,
    connected: bool = False,
    owner_subject: str = "",
    ch: _CHClient | None = None,
) -> int:
    """The namespace's active sources of one quota class: with `connected`, the sources on a
    person's own account, connected and worker sources alike; otherwise the rest, a
    source assigned to a worker subject among them, which has no owner."""
    if pg.enabled():
        return await pg_sources.active_count(
            org, namespace, connected=connected, owner_subject=owner_subject
        )
    row = await (ch or _default_client()).query_one(
        f"SELECT count() AS n FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND active "
        "AND (credential_mode IN ('connected', 'worker') AND owner_subject != '') "
        "= {connected:Bool} "
        "AND ({owner:String} = '' OR owner_subject = {owner:String})",
        params={"org": org, "ns": namespace, "connected": connected, "owner": owner_subject},
    )
    return int((row or {}).get("n") or 0)


async def connected_owner_namespaces(
    org: str, subject: str, kind: str, *, ch: _CHClient | None = None
) -> list[str]:
    """Include historical bindings hidden by a newer source of a different owner. In
    Postgres mode the frozen ClickHouse rows' namespaces are listed too (the module
    docstring)."""
    maximum = settings.knowledge_connected_registry_scan_limit
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT namespace FROM {TABLE} "
        "WHERE org = {org:String} AND owner_subject = {owner:String} "
        f"AND {NATIVE_ACCOUNT_BINDING} ORDER BY namespace LIMIT {{limit:UInt64}}",
        params={"org": org, "owner": subject, "kind": kind, "limit": maximum + 1},
    )
    names = [str(row["namespace"]) for row in rows]
    if pg.enabled():
        held = await pg_sources.connected_owner_namespaces(org, subject, kind, limit=maximum + 1)
        names = sorted({*names, *held})
    if len(names) > maximum:
        raise RuntimeError("connected_source_owner_bound")
    return names


async def erase_connected_owner(
    org: str, namespace: str, subject: str, kind: str, *, ch: _CHClient | None = None
) -> None:
    """The caller holds the stopped account and this namespace's source lease. In
    Postgres mode the Postgres rows go first, then main's delete of the ClickHouse rows the
    first boot copied."""
    if pg.enabled():
        await pg_sources.erase_connected_owner(org, namespace, subject, kind)
    await mutate_org(
        [org],
        f"DELETE FROM {TABLE} WHERE org = {{org:String}} AND namespace = {{ns:String}} "
        f"AND owner_subject = {{owner:String}} AND {NATIVE_ACCOUNT_BINDING}",
        params={"org": org, "ns": namespace, "owner": subject, "kind": kind},
        settings={"lightweight_deletes_sync": 2},
        client=ch or _default_client(),
    )


async def worker_owner_namespaces(
    org: str, subject: str, *, before: int | None, ch: _CHClient | None = None
) -> list[str]:
    """The namespaces holding a raw worker row `worker_owner_rows(before)` matches,
    read with sequential consistency so a row written on another replica is found. In
    Postgres mode the frozen ClickHouse rows' namespaces are listed too (the module
    docstring)."""
    maximum = settings.knowledge_connected_registry_scan_limit
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT DISTINCT namespace FROM {TABLE} WHERE {worker_owner_rows(before)} "
            "ORDER BY namespace LIMIT {limit:UInt64}",
            params={"org": org, "owner": subject, "before": before, "limit": maximum + 1},
        )
    names = [str(row["namespace"]) for row in rows]
    if pg.enabled():
        held = await pg_sources.worker_owner_namespaces(
            org, subject, before=before, limit=maximum + 1
        )
        names = sorted({*names, *held})
    if len(names) > maximum:
        raise RuntimeError("worker_source_owner_bound")
    return names


async def worker_owner_sources(
    org: str, namespace: str, subject: str, *, before: int | None, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """Each distinct registration, by name and id, among the namespace's raw worker rows
    `worker_owner_rows(before)` matches: what retirement needs to find its copies. In
    Postgres mode the frozen ClickHouse rows' registrations are listed too (the module
    docstring)."""
    rows = await _worker_owner_sources(org, namespace, subject, before, ch)
    pairs = [(str(row["name"]), str(row["source_id"])) for row in rows]
    if pg.enabled():
        held = await pg_sources.worker_owner_sources(org, namespace, subject, before=before)
        pairs = sorted({*pairs, *held})
    return [
        KnowledgeSource(
            org=org,
            namespace=namespace,
            name=name,
            kind="mcp",
            source_id=source_id,
            access=MIRRORED_ACCESS,
            credential_mode="worker",
            owner_subject=subject,
            active=False,
        )
        for name, source_id in pairs
    ]


async def _worker_owner_sources(
    org: str, namespace: str, subject: str, before: int | None, ch: _CHClient | None
) -> list[dict[str, Any]]:
    with sequential_reads():
        return await (ch or _default_client()).query_all(
            "SELECT DISTINCT name, toString(source_id) AS source_id "
            f"FROM {TABLE} WHERE namespace = {{ns:String}} AND {worker_owner_rows(before)} "
            "ORDER BY name, source_id",
            params={"org": org, "ns": namespace, "owner": subject, "before": before},
        )


async def erase_worker_owner(
    org: str, namespace: str, subject: str, *, before: int | None, ch: _CHClient | None = None
) -> None:
    """Delete every raw version of the owner's worker rows in the namespace that
    `worker_owner_rows(before)` matches. The caller holds this namespace's source lease,
    after the owner's Postgres worker rows are gone. In Postgres mode the registry's
    Postgres rows go first, then main's delete of the ClickHouse rows the first boot
    copied."""
    if pg.enabled():
        await pg_sources.erase_worker_owner(org, namespace, subject, before=before)
    await mutate_org(
        [org],
        f"DELETE FROM {TABLE} WHERE namespace = {{ns:String}} AND {worker_owner_rows(before)}",
        params={"org": org, "ns": namespace, "owner": subject, "before": before},
        settings={"lightweight_deletes_sync": 2},
        client=ch or _default_client(),
    )


def _history_columns(src: KnowledgeSource, history: WorkerSourceHistory) -> dict[str, str]:
    """A worker row's raw columns, its history unchanged except a crawl row's selected
    addresses, which retirement clears as it does a native crawl's."""
    return {
        "kind": history.legacy_kind,
        "source_kind": history.source_kind,
        "config_json": history.config_json,
        "items_json": history.items_json,
        "options_json": "{}" if src.credential_mode == "crawl" else history.options_json,
    }


def _raw_columns(src: KnowledgeSource) -> dict[str, str]:
    """The columns whose bytes another build may own. A worker row is written here only
    inactive; `insert_worker_registration` and `insert_assigned_source` write the
    active ones."""
    if is_worker_source(src):
        history = src.worker_history
        if src.active or history is None:
            raise ValueError("only inactive worker source history may be written")
        return _history_columns(src, history)
    # A live crawl source's options are written strictly; retirement and restore write a
    # retired one with no selectors, and the discovery switch and the pause below when on.
    retired_without = not src.active and not src.crawl_options
    stored = (
        Options.parse(src.crawl_options).stored()
        if src.credential_mode == "crawl" and not retired_without
        else {}
    )
    if src.credential_mode != "crawl":
        # A crawl source's options are its selectors and the options below: it is
        # mirrored, never mined, tagged or rechecked live (`takes_recheck`).
        stored = {
            **({"mine_decisions": False} if not src.mine_decisions else {}),
            **({MINING_ENABLED_AT: src.mining_enabled_at} if src.mining_enabled_at else {}),
            **({"repo": src.repo} if src.repo else {}),
            **({"kind_options": src.kind_options} if src.kind_options else {}),
            **({"rate_budget": src.rate_budget} if src.rate_budget else {}),
            **({READS_AS: src.reads_as} if src.reads_as else {}),
            **({RECHECK_AFTER_S: src.recheck_after_s} if src.recheck_after_s else {}),
            **({TENANT_KEY: src.tenant_key} if src.tenant_key else {}),
            **({DUPLICATE_REASON: src.duplicate_reason} if src.duplicate_reason else {}),
            **({COLLECTION_WIDE_ACK: src.collection_wide_ack} if src.collection_wide_ack else {}),
            **({UPSTREAM_RIGHTS: src.upstream_rights} if src.upstream_rights else {}),
            **({ACK_DUE_AT: src.ack_due_at} if src.ack_due_at else {}),
            **(
                {AUDIENCE_ADMISSION: audience_admission.stored(src.audience_admission)}
                if src.audience_admission
                else {}
            ),
        }
    if src.discover_org_wide:
        stored[DISCOVER_ORG_WIDE] = True
    if src.paused:
        # Every native mode keeps it, a crawl row beside its selectors as the switch above.
        stored[PAUSED] = True
    if (evidence := src.group_evidence.stored()) is not None:
        stored[GROUP_EVIDENCE] = evidence
    return {
        "kind": src.kind if id_list_config(src) is not None else "",
        "source_kind": src.kind,
        "config_json": json.dumps(stored_config(src), sort_keys=True),
        "items_json": json.dumps(src.items, sort_keys=True),
        "options_json": json.dumps(stored, sort_keys=True, separators=(",", ":")),
    }


async def insert_source(src: KnowledgeSource, *, ch: _CHClient | None = None) -> None:
    """Write `src` as a new full version row; `created_at` is carried forward. The
    version is left to the column's DEFAULT, the ClickHouse servers' clocks, not the
    writing replica's: the lease-serialized writes stay ordered while those clocks
    differ by less than the lease's handoff between writes."""
    await _insert(src, _raw_columns(src), ch=ch)


async def insert_retired(src: KnowledgeSource, queued: Retirement) -> None:
    """Under the Postgres authority, the inactive row of a source a removal retires and
    `queued`, the entry that queues the retirement of its copies, in one transaction: the
    removal and its entry commit together, or neither does."""
    source_retirements.check(queued)
    row = _row(src, _raw_columns(src))
    async with pg.transaction() as conn:
        await pg_source_retirements.put(queued, conn=conn)
        await governance_journal.governed_write(
            TABLE, [row], lambda: pg_sources.upsert(row, conn=conn), pg_conn=conn
        )


async def insert_worker_registration(src: KnowledgeSource, *, ch: _CHClient | None = None) -> None:
    """Write a new worker source registration: the only active worker row any path
    writes, and only one that decodes as a current registration. Every other write of a
    worker row goes through `insert_source`, which writes it inactive."""
    history = src.worker_history
    if not src.active or history is None:
        raise ValueError("only an active worker source registration may be written here")
    # Raises WorkerSourceRefused, a ValueError, for anything but a current registration.
    decode_worker_source(src)
    await _insert(src, _history_columns(src, history), ch=ch)


async def insert_assigned_source(src: KnowledgeSource, *, ch: _CHClient | None = None) -> None:
    """Write a source assigned to a worker subject, new or changed: the only writer of an
    active assigned row, and only of one that decodes as a current assignment."""
    history = src.worker_history
    if not src.active or history is None:
        raise ValueError("only an active assigned source may be written here")
    # Raises AssignedSourceRefused, a ValueError, for anything but a current assignment.
    decode_assigned_source(src)
    await _insert(src, _history_columns(src, history), ch=ch)


async def is_agent_home(
    org: str, namespace: str, *, tag: str, agent: str, ch: _CHClient | None = None
) -> bool:
    """Whether the namespace's directory row is active, carries `tag` and names `agent`
    as its owner: the row `auth.agents.ensure_namespace` writes for an agent's own
    namespace."""
    if pg.enabled():
        return await pg_registry.matches(
            "org = $1 AND namespace = $2 AND active AND $3 = ANY(tags) AND owner_email = $4",
            org,
            namespace,
            tag,
            agent,
        )
    row = await (ch or _default_client()).query_one(
        "SELECT 1 AS x FROM loom.namespaces FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND active "
        "AND has(tags, {tag:String}) AND owner_email = {agent:String} LIMIT 1",
        params={"org": org, "ns": namespace, "tag": tag, "agent": agent},
    )
    return row is not None


async def trust_made(
    org: str, namespace: str, *, prefix: str, claim_tag: str, ch: _CHClient | None = None
) -> bool:
    """Whether the namespace's directory row, active or released, carries a tag that
    starts with `prefix` and is not `claim_tag`: the mark a workload trust leaves on
    each agent's own namespace (`auth.agents.tag`), which no caller can set. An agent
    claim's mark starts the same way and names no trust."""
    if pg.enabled():
        return await pg_registry.matches(
            "org = $1 AND namespace = $2 AND EXISTS (SELECT 1 FROM unnest(tags) AS t(tag) "
            "WHERE starts_with(tag, $3) AND tag <> $4)",
            org,
            namespace,
            prefix,
            claim_tag,
        )
    row = await (ch or _default_client()).query_one(
        "SELECT 1 AS x FROM loom.namespaces FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND arrayExists(t -> startsWith(t, {prefix:String}) AND t != {claim:String}, tags) "
        "LIMIT 1",
        params={"org": org, "ns": namespace, "prefix": prefix, "claim": claim_tag},
    )
    return row is not None


async def lent_by(org: str, namespace: str, subject: str, *, ch: _CHClient | None = None) -> bool:
    """Whether the namespace holds a live grant `subject` made to another subject
    (`grants.share_agent` writes the lending agent as `granted_by`). The admin grant an
    agent's own namespace starts with names the agent on both sides and is no share."""
    if pg.enabled():
        return await pg_grants.exists(
            f"org = $1 AND namespace = $2 AND granted_by = $3 AND subject <> $3 AND {LIVE_GRANT}",
            org,
            namespace,
            subject,
        )
    row = await (ch or _default_client()).query_one(
        "SELECT 1 AS x FROM loom.namespace_grants FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        f"AND granted_by = {{by:String}} AND subject != {{by:String}} AND {LIVE_GRANT} LIMIT 1",
        params={"org": org, "ns": namespace, "by": subject},
    )
    return row is not None


# An assigned source keeps its copies in the namespace or, mirrored, in its mirror.
_ASSIGNED_ACCESS = f"access IN ('{NAMESPACE_ACCESS}', '{MIRRORED_ACCESS}')"


async def holds_assigned(org: str, namespace: str, *, ch: _CHClient | None = None) -> bool:
    """Whether the namespace holds an active source assigned to a worker subject."""
    if pg.enabled():
        return await pg_sources.holds_assigned(org, namespace)
    row = await (ch or _default_client()).query_one(
        f"SELECT 1 AS x FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND active "
        f"AND credential_mode = 'worker' AND {_ASSIGNED_ACCESS} "
        "AND worker_subject != '' LIMIT 1",
        params={"org": org, "ns": namespace},
    )
    return row is not None


class AssignedStamp(NamedTuple):
    """An active assigned source as the check of its copies' freshness reads it: its
    key, its id, when it was created, its acknowledgement's deadline ('' for none) and,
    of one with a deadline, whether it holds its upstream rights' declaration."""

    namespace: str
    name: str
    source_id: str
    created_at: datetime
    ack_due_at: str = ""
    declared: bool = False


async def assigned_in(
    org: str, namespaces: list[str], *, limit: int, ch: _CHClient | None = None
) -> list[AssignedStamp]:
    """The active sources assigned to a worker subject in `namespaces` of `org` that keep
    their copies in the namespace itself (`access` `namespace`; a mirrored one keeps them
    in the mirror, each judged by its own list), by namespace and name, `limit` at most:
    a read on the sorting key prefix `(org, namespace)`. One statement for the names one
    parameter carries (`ch_params`), and one more for each further such list."""
    if pg.enabled():
        rows = await pg_sources.assigned_in(org, namespaces, limit=limit)
    else:
        rows = await _assigned_in(org, namespaces, limit, ch)
    stamps = []
    for r in rows:
        options = json_object(str(r.get("options_json") or ""))
        stamps.append(
            AssignedStamp(
                str(r["namespace"]),
                str(r["name"]),
                str(r["source_id"]),
                as_aware_utc(r["created_at"]),
                text_option(options, ACK_DUE_AT),
                bool(object_option(options, UPSTREAM_RIGHTS)),
            )
        )
    return stamps


async def _assigned_in(
    org: str, namespaces: list[str], limit: int, ch: _CHClient | None
) -> list[dict[str, Any]]:
    client = ch or _default_client()
    rows: list[dict[str, Any]] = []
    for names in ch_params.chunks(namespaces):
        rows += await client.query_all(
            "SELECT namespace, name, toString(source_id) AS source_id, created_at, "
            f"if({_HOLDS_DUE}, options_json, '') AS options_json FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace IN {names:Array(String)} AND active "
            f"AND credential_mode = 'worker' AND access = '{NAMESPACE_ACCESS}' "
            "AND worker_subject != '' ORDER BY namespace, name LIMIT {limit:UInt32}",
            params={"org": org, "names": names, "limit": limit - len(rows)},
        )
        if len(rows) >= limit:
            break
    return rows


async def assigned_to(
    org: str, namespace: str, subject: str, *, limit: int, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """The namespace's active sources assigned to the worker subject `subject`, by name,
    `limit` at most: one read of the namespace's key range."""
    if pg.enabled():
        found = await pg_sources.assigned_to(org, namespace, subject, limit=limit)
        return [_source(r) for r in found]
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND active "
        f"AND credential_mode = 'worker' AND {_ASSIGNED_ACCESS} "
        "AND worker_subject = {subject:String} AND worker_subject != '' "
        "ORDER BY name LIMIT {limit:UInt32}",
        params={"org": org, "ns": namespace, "subject": subject, "limit": limit},
    )
    return [_source(r) for r in rows]


# Sources one worker subject is offered across an org: a subject serves no more, and
# further sources take another subject.
SUBJECT_SOURCES_MAX = 2000  # not a setting: a bound on one statement


class SubjectSource(NamedTuple):
    """An active source assigned to a worker subject as that subject's poll reads it:
    its key, its row version, its registration without its items, its id, who reads
    its copies (`access`) and its stored options, which say whether it runs identity
    turns."""

    namespace: str
    name: str
    version: int
    config_json: str
    source_id: str
    access: str
    options_json: str


async def assigned_across(
    org: str, subject: str, *, ch: _CHClient | None = None
) -> list[SubjectSource]:
    """The org's active sources assigned to the worker subject `subject`, whichever
    namespace holds them, by namespace and name, SUBJECT_SOURCES_MAX at most: the poll of
    a subject with no namespace of its own. One read on the sorting key prefix `org`
    that answers only rows naming `subject`, and never their items."""
    if pg.enabled():
        rows = await pg_sources.assigned_across(org, subject, limit=SUBJECT_SOURCES_MAX)
    else:
        rows = await _assigned_across(org, subject, ch)
    return [
        SubjectSource(
            str(r["namespace"]),
            str(r["name"]),
            int(r["version"]),
            str(r["config_json"] or ""),
            str(r["source_id"]),
            str(r["access"]),
            str(r.get("options_json") or ""),
        )
        for r in rows
    ]


async def _assigned_across(org: str, subject: str, ch: _CHClient | None) -> list[dict[str, Any]]:
    return await (ch or _default_client()).query_all(
        "SELECT namespace, name, version, config_json, toString(source_id) AS source_id, "
        f"access, options_json FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND active "
        f"AND credential_mode = 'worker' AND {_ASSIGNED_ACCESS} "
        "AND worker_subject = {subject:String} AND worker_subject != '' "
        f"ORDER BY namespace, name LIMIT {SUBJECT_SOURCES_MAX}",
        params={"org": org, "subject": subject},
    )


# Rows one scan of the assigned sources returns; the scan resumes past the last.
ASSIGNED_PAGE_SIZE = 1000  # not a setting: a bound on one statement


class AssignedRow(NamedTuple):
    """An active assigned source as the copy age scan reads it: its identity, when it
    was created, its org's SHA-256 in hex, which the scan orders and resumes by (an org
    is up to 2,048 bytes, a worker's resume cursor 512 characters), whether its
    assignment is paused, its `access`, and the `permission_lag_bound_s` its assignment
    states, 0 for none."""

    org: str
    namespace: str
    name: str
    source_id: str
    created_at: datetime
    org_cursor: str
    paused: bool
    access: str = NAMESPACE_ACCESS
    stated_bound_s: int = 0


async def assigned_sources_page(
    after: tuple[str, str, str], *, ch: _CHClient | None = None
) -> list[AssignedRow]:
    """The active sources assigned to a worker subject, of every org, past `after` (an
    org's hash, a namespace, a name) in that order, ASSIGNED_PAGE_SIZE at most: the
    retirement worker's discovery, which reads the assignment's pause flag and stated
    bound and no other part of the config, no item and no subject."""
    if pg.enabled():
        found = await pg_sources.assigned_page(after, limit=ASSIGNED_PAGE_SIZE)
        rows = [{**r, **_assignment_terms(str(r["config_json"]))} for r in found]
    else:
        rows = await _assigned_sources_page(after, ch)
    return [
        AssignedRow(
            str(r["org"]),
            str(r["namespace"]),
            str(r["name"]),
            str(r["source_id"]),
            as_aware_utc(r["created_at"]),
            str(r["org_cursor"]),
            bool(r["paused"]),
            str(r["access"]),
            int(r["stated_bound_s"]),
        )
        for r in rows
    ]


def _assignment_terms(config_json: str) -> dict[str, Any]:
    """The assignment's pause flag and stated bound, as ClickHouse reads them:
    `JSONExtractBool` of `paused` and `JSONExtractUInt` of `permission_lag_bound_s` in
    `JSONExtractString(config_json, ASSIGNMENT)`."""
    try:
        outer = json.loads(config_json)
        inner = json.loads(outer[ASSIGNMENT]) if isinstance(outer, dict) else None
    except (ValueError, KeyError, TypeError, RecursionError):
        inner = None
    terms = inner if isinstance(inner, dict) else {}
    bound = terms.get("permission_lag_bound_s")
    stated = isinstance(bound, int) and not isinstance(bound, bool) and bound > 0
    return {"paused": terms.get("paused") is True, "stated_bound_s": bound if stated else 0}


# A stored bound counts only in the shape the reader takes (`assigned_config`): a JSON
# integer in the assignment's JSON text. One stored in any other shape makes the source
# unreadable, not read at the cap. `pg_sources.count_bound_above` reads the same rows.
_BOUND_ABOVE = f"""
WITH JSONExtractString(config_json, {{key:String}}) AS assignment
SELECT count() AS n FROM {TABLE} FINAL
WHERE active AND credential_mode = 'worker' AND access = '{MIRRORED_ACCESS}'
  AND worker_subject != '' AND JSONType(config_json, {{key:String}}) = 'String'
  AND JSONType(assignment, 'permission_lag_bound_s') = 'Int64'
  AND JSONExtractInt(assignment, 'permission_lag_bound_s') > {{cap:UInt32}}
"""


async def count_bound_above(cap_s: int, *, ch: _CHClient | None = None) -> int:
    """How many active mirrored sources assigned to a worker subject, of every org, store a
    `permission_lag_bound_s` above `cap_s`: the sources every read holds to the cap."""
    if pg.enabled():
        return await pg_sources.count_bound_above(cap_s)
    row = await (ch or _default_client()).query_one(
        _BOUND_ABOVE, params={"key": ASSIGNMENT, "cap": cap_s}
    )
    return int((row or {}).get("n") or 0)


async def _assigned_sources_page(
    after: tuple[str, str, str], ch: _CHClient | None
) -> list[dict[str, Any]]:
    return await (ch or _default_client()).query_all(
        "SELECT org, namespace, name, source_id, created_at, hex(SHA256(org)) AS org_cursor, "
        "JSONExtractBool(JSONExtractString(config_json, {key:String}), 'paused') AS paused, "
        "JSONExtractUInt(JSONExtractString(config_json, {key:String}), "
        f"'permission_lag_bound_s') AS stated_bound_s, access FROM {TABLE} FINAL "
        f"WHERE active AND credential_mode = 'worker' AND {_ASSIGNED_ACCESS} "
        "AND worker_subject != '' "
        "AND (org_cursor, namespace, name) > ({org_hash:String}, {ns:String}, {name:String}) "
        f"ORDER BY org_cursor, namespace, name LIMIT {ASSIGNED_PAGE_SIZE}",
        params={"org_hash": after[0], "ns": after[1], "name": after[2], "key": ASSIGNMENT},
    )


async def turn_holder(lease_name: str, *, ch: _CHClient | None = None) -> leases.HolderRow | None:
    """Who holds a source's turn lease (`domain.turn_lease_name`), since when, and whether
    the hold has lapsed, on the lease store's clock; None when nobody holds it."""
    return await leases.holder_row(lease_name, ch=ch)


async def release_turn(lease_name: str, holder: str, *, ch: _CHClient | None = None) -> None:
    """Delete a source's turn lease while `holder` holds it: a turn a worker subject
    claimed is released by a later request, which holds no `Lease` of it."""
    await leases.release_as(lease_name, holder, ch=ch)


async def _insert(src: KnowledgeSource, raw: dict[str, str], *, ch: _CHClient | None) -> None:
    row = _row(src, raw)
    if pg.enabled():
        # Before governed_write records a narrowing that never commits.
        pg_sources.refuse(row)

    async def write() -> None:
        if pg.enabled():
            await pg_sources.upsert(row)
            return
        await (ch or _default_client()).insert(TABLE, [row])

    await governance_journal.governed_write(TABLE, [row], write)


def _row(src: KnowledgeSource, raw: dict[str, str]) -> dict[str, Any]:
    now = naive_utc_now_seconds()
    return {
        "org": src.org,
        "namespace": src.namespace,
        "name": src.name,
        "source_id": src.source_id,
        **raw,
        "credential_enc": src.credential_enc,
        "secret_enc": src.secret_enc,
        "access": src.access,
        "credential_mode": src.credential_mode,
        "owner_subject": src.owner_subject,
        "connection_id": src.connection_id,
        "registrant_subject": src.registrant_subject,
        "approval_enc": src.approval_enc,
        "crawl_generation": src.crawl_generation,
        "crawl_customer_id": src.crawl_customer_id,
        "crawl_credential_hash": src.crawl_credential_hash,
        "worker_subject": src.worker_subject,
        "created_by": src.created_by,
        "active": src.active,
        "pending_delete": src.pending_delete,
        "created_at": src.created_at or now,
        "updated_at": now,
        "tier": src.tier,
        "tier_override": src.tier_override,
    }


# A row whose stored options hold an audience admission, whose bindings name their
# accountable people: a native row's own options, or a worker row's history options, the
# same column. `_NAMES_PEOPLE` also matches a reads_as mapping, whose principals name
# people.
_HOLDS_ADMISSION = f"JSONHas(options_json, '{AUDIENCE_ADMISSION}')"
_NAMES_PEOPLE = f"(JSONHas(options_json, '{READS_AS}') OR {_HOLDS_ADMISSION})"


async def admission_holders(
    org: str, *, frozen: bool = False, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """Every row of the org, active or not, whose options hold an audience admission, in
    the registry, or with `frozen` the ClickHouse rows the first boot copied under the
    Postgres authority (the module docstring): a user erasure's listing of the bindings
    that may name the user. A decision statement, read in sequence: a row it misses keeps
    the person."""
    if pg.enabled() and not frozen:
        return [_source(r) for r in await pg_sources.admission_rows(org)]
    with decision_reads(), sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
            f"WHERE org = {{org:String}} AND {_HOLDS_ADMISSION}",
            params={"org": org},
        )
    return [_source(r) for r in rows]


async def write_erased(
    rows: Sequence[KnowledgeSource], *, frozen: bool = False, ch: _CHClient | None = None
) -> None:
    """A user erasure's rewrite of `rows` (`domain.accountable_forgotten`), read under the
    sources lease of their namespace the caller holds, each a new version in the
    registry, or with `frozen` in ClickHouse beside the Postgres authority, whose rows
    there no writer but the erasure steps reaches: a worker row's history bytes as read
    but for its options. Outside the governance journal, as the retirement's rows
    (`_retire_where`): an erasure is no governance change."""
    written = [_row(s, _erased_columns(s)) for s in rows]
    if not written:
        return
    if pg.enabled() and not frozen:
        for row in written:
            await pg_sources.upsert(row)
        return
    await (ch or _default_client()).insert(TABLE, written)


def _erased_columns(src: KnowledgeSource) -> dict[str, str]:
    """`write_erased`'s raw columns of `src`: a worker row's history, active or not."""
    history = src.worker_history
    if is_worker_source(src) and history is not None:
        return _history_columns(src, history)
    return _raw_columns(src)


async def retire_frozen(org: str, namespaces: list[str], *, ch: _CHClient | None = None) -> int:
    """In Postgres mode, the namespace erasure's ClickHouse leg: each row of `namespaces`
    the first boot copied into Postgres and left here that is still active or holds a
    credential, a reads_as mapping or an audience admission, written retired
    (`domain.retired`) as on a ClickHouse-only deployment, so a Postgres restore that
    copies them again finds them retired. How many."""
    sealed = "credential_enc != '' OR secret_enc != '' OR approval_enc != ''"
    return await _retire_where(org, namespaces, f"(active OR {sealed} OR {_NAMES_PEOPLE})", ch=ch)


async def retire_mapped(org: str, namespaces: list[str], *, ch: _CHClient | None = None) -> int:
    """On ClickHouse, the namespace erasure's pass after its sources are retired: each
    inactive row of `namespaces` whose options still hold a reads_as mapping or an
    audience admission, as a build that does not know the key leaves the row of an
    assigned source it retires, written retired (`domain.retired`). How many."""
    return await _retire_where(org, namespaces, f"NOT active AND {_NAMES_PEOPLE}", ch=ch)


async def _retire_where(
    org: str, namespaces: list[str], condition: str, *, ch: _CHClient | None
) -> int:
    """Each row of `namespaces` that `condition` holds for, written retired, its
    `pending_delete` kept. How many."""
    if not namespaces:
        return 0
    client = ch or _default_client()
    # A decision statement: a row this listing misses keeps what the erasure clears.
    with decision_reads():
        rows = await client.query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace IN {names:Array(String)} "
            f"AND {condition}",
            params={"org": org, "names": namespaces},
        )
    written = []
    for row in rows:
        src = retired(_source(row), bool(row.get("pending_delete")))
        written.append(_row(src, _raw_columns(src)))
    if written:
        await client.insert(TABLE, written)
    return len(written)


async def read_states(
    org: str,
    namespace: str,
    sources: Mapping[str, str],
    *,
    maps: bool = False,
    entries: Mapping[str, Mapping[str, Collection[str]]] | None = None,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, str]]:
    """{name: {state_value, detail}} of the sources that have a sync state, `sources`
    being {name: source id}. In Postgres mode a state written for another source id is
    none, and `detail` holds the maps keyed by document (`DOCUMENT_MAPS`) only with
    `maps`, or the entries `entries` names ({name: {map: keys}}); a read that feeds a
    write of the state passes `maps`, or the write would drop them. ClickHouse-only
    ignores the ids, `maps` and `entries`: its rows carry every field."""
    if not sources:
        return {}
    if pg.enabled():
        states = await _pg_states(
            [(org, namespace, name, source_id) for name, source_id in sources.items()],
            maps=maps,
            entries=entries,
        )
        return {name: state for (_, _, name), state in states.items()}
    keys = {state_key(n): n for n in sources}
    rows = await (ch or _default_client()).query_all(
        f"SELECT state_key, state_value, detail FROM {STATE_TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND state_key IN {keys:Array(String)}",
        params={"org": org, "ns": namespace, "keys": list(keys)},
    )
    return {
        keys[str(r["state_key"])]: {
            "state_value": str(r.get("state_value") or ""),
            "detail": str(r.get("detail") or ""),
        }
        for r in rows
    }


# The members of a Slack source's sync state that the waiting-channel read takes: its
# channel entries, the confirmations given for them and for the mining notice, and its
# config copy, whose window a confirmation's notice names; and, as text, when its mining
# was last turned on.
_FOLLOW_MEMBERS = ("slack_channels", "follow_confirmed", "slack_config", "mining_confirmed")
_FOLLOW_TEXT = ("mining_on_at",)
_FOLLOW_STATES = (
    "SELECT state_key, "
    + ", ".join(f"JSONExtractRaw(detail, '{m}') AS {m}" for m in _FOLLOW_MEMBERS)
    + ", "
    + ", ".join(f"JSONExtractString(detail, '{m}') AS {m}" for m in _FOLLOW_TEXT)
    + f" FROM {STATE_TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} "
    "AND state_key IN {keys:Array(String)}"
)


async def read_follow_states(
    org: str, namespace: str, sources: Mapping[str, str], *, ch: _CHClient | None = None
) -> dict[str, dict[str, Any]]:
    """{name: {slack_channels, follow_confirmed, slack_config, mining_confirmed,
    mining_on_at}} of the sources that have a sync state, `sources` being {name: source
    id}, an object member {} and a text one '' when absent: what the count of the channels
    waiting for their notice reads on every badge poll. ClickHouse answers these members
    alone, not the rest of `detail` (its maps by document among it); a Postgres head's
    `detail` holds no map by document, so `read_states` serves it."""
    if not sources:
        return {}
    if pg.enabled():
        states = await read_states(org, namespace, sources)
        details = {name: json_object(state["detail"]) for name, state in states.items()}
        return {name: _follow_members(detail) for name, detail in details.items()}
    keys = {state_key(n): n for n in sources}
    rows = await (ch or _default_client()).query_all(
        _FOLLOW_STATES, params={"org": org, "ns": namespace, "keys": list(keys)}
    )
    return {
        keys[str(r["state_key"])]: _follow_members(
            {m: json_object(str(r.get(m) or "")) for m in _FOLLOW_MEMBERS}
            | {m: r.get(m) for m in _FOLLOW_TEXT}
        )
        for r in rows
    }


def _follow_members(detail: Mapping[str, Any]) -> dict[str, Any]:
    """The members `read_follow_states` answers of a sync state's `detail`: an object
    member {} and a text one '' when absent or of another type."""
    objects = {m: v if isinstance(v := detail.get(m), dict) else {} for m in _FOLLOW_MEMBERS}
    return objects | {m: v if isinstance(v := detail.get(m), str) else "" for m in _FOLLOW_TEXT}


# The member of a sync state a source's removal writes, which the governance pass's link
# repair reads alone.
_REMOVAL_MARKS = (
    f"SELECT namespace, state_key, JSONExtractRaw(detail, '{REMOVAL_MARK}') AS mark "
    f"FROM {STATE_TABLE} FINAL "
    "WHERE org = {org:String} "
    "AND (namespace, state_key) IN {keys:Array(Tuple(String, String))}"
)


async def read_removal_marks(
    org: str, sources: Mapping[tuple[str, str], str], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], dict[str, Any]]:
    """{(namespace, name): removal mark} of the sources of `org` whose sync state holds
    one (`REMOVAL_MARK`), `sources` being {(namespace, name): source id}, as
    `read_states_of` reads them. ClickHouse answers the member alone, not the rest of
    `detail` (its maps by document among it); a Postgres head's `detail` holds no map by
    document, so `read_states_of` serves it. A decision statement: it chooses which
    removed sources the governance pass retracts."""
    if not sources:
        return {}
    if pg.enabled():
        states = await read_states_of(org, sources)
        details = {key: json_object(state["detail"]) for key, state in states.items()}
        return {
            key: detail[REMOVAL_MARK]
            for key, detail in details.items()
            if isinstance(detail.get(REMOVAL_MARK), dict)
        }
    keys = {(namespace, state_key(name)): (namespace, name) for namespace, name in sources}
    client = ch or _default_client()
    marks: dict[tuple[str, str], dict[str, Any]] = {}
    with decision_reads():
        for some in ch_params.chunks(list(keys)):
            for r in await client.query_all(_REMOVAL_MARKS, params={"org": org, "keys": some}):
                if mark := json_object(str(r.get("mark") or "")):
                    marks[keys[(str(r["namespace"]), str(r["state_key"]))]] = mark
    return marks


# The members of a source's sync state the scheduled probes read once a source can be due:
# its status, its governance block, its last probe's record, and a Slack source's config
# copy, which its probe checks the credential against, so a probe reads no state of its own
# before its write.
_PROBE_MEMBERS = ("status", "blocked", "probe", "slack_config")
_PROBE_COLUMNS = ", ".join(f"JSONExtractRaw(detail, '{m}') AS {m}" for m in _PROBE_MEMBERS)


def _raw_member(raw: str) -> Any:
    """A member `JSONExtractRaw` answered; None for an absent or unreadable one."""
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


async def read_probe_states(
    sources: Mapping[tuple[str, str, str], str],
    statuses: Collection[str],
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """{(org, namespace, name): {status, blocked, probe, slack_config}} of the sources whose
    sync state's status is one of `statuses`, `sources` being {(org, namespace, name):
    source id}, of any org: what the scheduled probes read once a source can be due.
    ClickHouse answers those members alone, not the rest of `detail` (its maps by document
    among it), in one statement whatever the number of sources, the keys bound within form
    fields (`ch_params.one_of`); a Postgres head's `detail` holds no map by document, so
    `read_states_across` serves it."""
    if not sources:
        return {}
    if pg.enabled():
        states = await read_states_across(sources)
        details = {key: json_object(state["detail"]) for key, state in states.items()}
        return {
            key: {m: detail.get(m) for m in _PROBE_MEMBERS}
            for key, detail in details.items()
            if detail.get("status") in statuses
        }
    keys = {(org, ns, state_key(name)): (org, ns, name) for org, ns, name in sources}
    keyed, bound = ch_params.one_of(
        "(org, namespace, state_key)", list(keys), "keys", of="Tuple(String, String, String)"
    )
    rows = await (ch or _default_client()).query_all(
        f"SELECT org, namespace, state_key, {_PROBE_COLUMNS} FROM {STATE_TABLE} FINAL "
        f"WHERE {keyed} AND JSONExtractString(detail, 'status') IN {{statuses:Array(String)}} "
        "LIMIT {lim:UInt32}",
        params={**bound, "statuses": sorted(statuses), "lim": len(keys)},
    )
    return {
        keys[(str(r["org"]), str(r["namespace"]), str(r["state_key"]))]: {
            m: _raw_member(str(r.get(m) or "")) for m in _PROBE_MEMBERS
        }
        for r in rows
    }


async def read_states_by_id(
    org: str,
    namespace: str,
    sources: Collection[tuple[str, str]],
    *,
    entries: Mapping[str, Mapping[str, Collection[str]]] | None = None,
) -> dict[tuple[str, str], dict[str, str]]:
    """{(name, source id): {state_value, detail}} of the `sources` pairs that have a sync
    state, as `read_states` reads them, where a name may come with more than one id. In
    Postgres mode a state is read for the id it was written for, so each further id of a
    name takes one more read; ClickHouse-only keeps one state a name, which one read
    serves to each of its ids."""
    if not pg.enabled():
        states = await read_states(org, namespace, dict(sources), entries=entries)
        return {(name, sid): states[name] for name, sid in sources if name in states}
    rounds: list[dict[str, str]] = []
    for name, source_id in sorted(sources):
        free = next((r for r in rounds if name not in r), None)
        if free is None:
            free = {}
            rounds.append(free)
        free[name] = source_id
    found: dict[tuple[str, str], dict[str, str]] = {}
    for asked in rounds:
        states = await read_states(org, namespace, asked, entries=entries)
        found |= {(name, sid): states[name] for name, sid in asked.items() if name in states}
    return found


async def read_states_of(
    org: str,
    sources: Mapping[tuple[str, str], str],
    *,
    maps: bool = False,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], dict[str, str]]:
    """{(namespace, name): {state_value, detail}} of the sources of `org` that have a sync
    state, `sources` being {(namespace, name): source id}, as `read_states` reads them:
    one statement for sources that span namespaces. On ClickHouse it reads the sorting
    key `(org, namespace, state_key)`, one more statement for each further list of keys
    one parameter carries (`ch_params`)."""
    if not sources:
        return {}
    if pg.enabled():
        states = await _pg_states(
            [(org, ns, name, source_id) for (ns, name), source_id in sources.items()], maps=maps
        )
        return {(ns, name): state for (_, ns, name), state in states.items()}
    keys = {(namespace, state_key(name)): (namespace, name) for namespace, name in sources}
    client = ch or _default_client()
    rows: list[dict[str, Any]] = []
    for some in ch_params.chunks(list(keys)):
        rows += await client.query_all(
            f"SELECT namespace, state_key, state_value, detail FROM {STATE_TABLE} FINAL "
            "WHERE org = {org:String} "
            "AND (namespace, state_key) IN {keys:Array(Tuple(String, String))}",
            params={"org": org, "keys": some},
        )
    return {
        keys[(str(r["namespace"]), str(r["state_key"]))]: {
            "state_value": str(r.get("state_value") or ""),
            "detail": str(r.get("detail") or ""),
        }
        for r in rows
    }


# Keys one Postgres read of the sync pass binds.
STATES_PAGE = 10_000  # not a setting: a bound on one statement


async def read_states_across(
    sources: Mapping[tuple[str, str, str], str], *, maps: bool = False
) -> dict[tuple[str, str, str], dict[str, str]]:
    """{(org, namespace, name): {state_value, detail}} of sources of any org, `sources`
    being {(org, namespace, name): source id}, as `read_states` reads them: the sync
    pass's read. In Postgres mode one statement each STATES_PAGE keys; on ClickHouse one
    `read_states` a namespace, in turn."""
    out: dict[tuple[str, str, str], dict[str, str]] = {}
    if pg.enabled():
        keys = [(org, ns, name, source_id) for (org, ns, name), source_id in sources.items()]
        for start in range(0, len(keys), STATES_PAGE):
            out |= await _pg_states(keys[start : start + STATES_PAGE], maps=maps)
        return out
    by_namespace: dict[tuple[str, str], dict[str, str]] = {}
    for (org, ns, name), source_id in sources.items():
        by_namespace.setdefault((org, ns), {})[name] = source_id
    for (org, ns), names in sorted(by_namespace.items()):
        for name, state in (await read_states(org, ns, names)).items():
            out[(org, ns, name)] = state
    return out


# The team id of each Slack source of a namespace, active or removed, in the two places
# `slack_sources.config_of` reads it: the registry row's config, and the copy in its sync
# state, which an older build's rewrite of the row leaves in place. Only a Slack source
# holds either key, so neither leg names a kind.
_ROW_TEAMS = (
    f"SELECT JSONExtractString(config_json, 'team_id') AS team_id FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String}"
)
_STATE_TEAMS = (
    f"SELECT JSONExtractString(detail, 'slack_config', 'team_id') AS team_id "
    f"FROM {STATE_TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND startsWith(state_key, {p:String})"
)


async def slack_team_ids(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> tuple[str, ...]:
    """The distinct team ids of the namespace's Slack sources, sorted, MAX_SLACK_TEAMS at
    most: a source's row's and its sync state's copy, the empty one left out. On ClickHouse
    one statement over both tables, each leg on its sorting-key prefix; the prefix's colon
    keeps out the governance, exclusions and retirement rows. In Postgres mode the rows
    are the namespace's rows of the Postgres registry, active or removed, and the copies
    its heads of loom.cursors."""
    if pg.enabled():
        await pg_cursors.require_done(SYNC_STATE_COPY)
        configs = await pg_sources.configs(org, namespace)
        details = await pg_cursors.details(SYNC_STATE_CONSUMER, org, namespace)
        teams = {_team(json_object(c)) for c in configs}
        teams.update(_team(json_object(d).get("slack_config")) for d in details)
    else:
        rows = await (ch or _default_client()).query_all(
            f"SELECT DISTINCT team_id FROM ({_ROW_TEAMS} UNION ALL {_STATE_TEAMS}) "
            "WHERE team_id != '' ORDER BY team_id LIMIT {lim:UInt32}",
            params={"org": org, "ns": namespace, "lim": MAX_SLACK_TEAMS, "p": STATE_KEY_PREFIX},
        )
        teams = {str(r["team_id"]) for r in rows}
    return tuple(sorted(teams - {""})[:MAX_SLACK_TEAMS])


async def slack_follow_details(*, limit: int) -> list[str]:
    """The sync state `detail` of every active Slack source, `limit` at most, under the
    Postgres authority (`loom.knowledge.slack_follow_lag_seconds`). On ClickHouse the
    probe's own statement reads them."""
    await pg_cursors.require_done(SYNC_STATE_COPY)
    return await pg_sources.slack_follow_details(SYNC_STATE_CONSUMER, limit=limit)


async def unshare_due_bys(*, limit: int) -> list[str]:
    """When each active `notion` source passes its unshare bound, `limit` at most, under the
    Postgres authority (`loom.knowledge.unshare_pass_overdue_seconds`). On ClickHouse the
    probe's own statement reads them."""
    await pg_cursors.require_done(SYNC_STATE_COPY)
    return await pg_sources.unshare_due_bys(SYNC_STATE_CONSUMER, limit=limit)


def _team(config: Any) -> str:
    """The team id of a Slack config, a source row's or its sync state's copy; '' when it
    holds none."""
    team = config.get("team_id") if isinstance(config, dict) else None
    return team if isinstance(team, str) else ""


async def _pg_states(
    keys: list[tuple[str, str, str, str]],
    *,
    maps: bool,
    entries: Mapping[str, Mapping[str, Collection[str]]] | None = None,
) -> dict[tuple[str, str, str], dict[str, str]]:
    """The heads of `keys` ((org, namespace, scope, source id)) with the members the read
    asks for spliced into their detail, by (org, namespace, scope)."""
    await pg_cursors.require_done(SYNC_STATE_COPY)
    # No Postgres row holds a key it cannot store.
    heads = await pg_cursors.get_many(
        SYNC_STATE_CONSUMER, [k for k in keys if not pg.unstorable(k)]
    )
    held: dict[tuple[str, str, str], list[tuple[str, str]]] = {}
    if maps:
        for h in heads:
            key = (h.org, h.namespace, h.scope)
            held[key] = await pg_cursors.members(SYNC_STATE_CONSUMER, *key)
    elif entries:
        wanted = [
            (h.org, h.namespace, h.scope, name, member_entry(k))
            for h in heads
            for name, named in (entries.get(h.scope) or {}).items()
            for k in named
        ]
        for m in await pg_cursors.entries(SYNC_STATE_CONSUMER, wanted):
            held.setdefault((m.org, m.namespace, m.scope), []).append((m.map, m.member))
    return {
        (h.org, h.namespace, h.scope): {
            "state_value": h.value,
            "detail": spliced(h.detail, held.get((h.org, h.namespace, h.scope), [])),
        }
        for h in heads
    }


def member_entry(key: Any) -> str:
    """The `entry` of a map's entry in loom.cursor_entries: the hex SHA-256 of its JSON key
    text, a fixed 64 bytes whatever the length of the address it names."""
    return hashlib.sha256(_key_text(key).encode()).hexdigest()


def _key_text(key: Any) -> str:
    # A key json.dumps would write as text: a str as it is, anything else as its JSON.
    return json.dumps(key if isinstance(key, str) else json.dumps(key))


def state_row(source_id: str, state_value: str, detail: dict[str, Any]) -> pg_cursors.Row:
    """A sync state as a loom.cursors row: each map keyed by document (`DOCUMENT_MAPS`)
    that holds an object goes to the members, one an entry, and the rest to `detail` as
    the ASCII JSON text ClickHouse stores; the typed columns are read from `detail` here,
    so Postgres parses no JSON. An empty map writes no member and reads back absent."""
    members: dict[str, dict[str, str]] = {}
    rest: dict[str, Any] = {}
    for name, value in detail.items():
        if name in DOCUMENT_MAPS and isinstance(value, dict):
            members[name] = {
                member_entry(k): f"{_key_text(k)}:{json.dumps(v, sort_keys=True)}"
                for k, v in value.items()
            }
        else:
            rest[name] = value
    status = detail.get("status")
    return pg_cursors.Row(
        source_id=source_id,
        # A stamp is an RFC 3339 time or ''; one Postgres cannot store lists in full next.
        value="" if pg.unstorable(state_value) else state_value,
        detail=json.dumps(rest, sort_keys=True),
        status=status if isinstance(status, str) and not pg.unstorable(status) else "",
        last_synced_at=_synced_at(detail.get("last_synced_at")),
        verified_gap_s=_gap(detail.get("verified_gap_s")),
        members={name: held for name, held in members.items() if held},
    )


def _synced_at(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return as_aware_utc(at)


def _gap(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**63:
        return value
    return None


def spliced(detail: str, members: list[tuple[str, str]]) -> str:
    """`detail` with `members` ((map, member text)) as its maps, one JSON object text
    built with no parse; `detail` as stored when there are none."""
    if not members:
        return detail
    maps: dict[str, list[str]] = {}
    for name, text in members:
        maps.setdefault(name, []).append(text)
    parts = ", ".join(f"{json.dumps(name)}: {{{', '.join(texts)}}}" for name, texts in maps.items())
    body = detail.strip()
    if body in ("", "{}"):
        return "{" + parts + "}"
    return f"{body[:-1]}, {parts}}}"


class GapSource(NamedTuple):
    """An active assigned source and the seconds between its last two verified turns."""

    org: str
    namespace: str
    name: str
    gap_seconds: int


# The active sources assigned to a worker subject, of every org.
_ASSIGNED_WHERE = (
    f"active AND credential_mode = 'worker' AND {_ASSIGNED_ACCESS} AND worker_subject != ''"
)


async def sources_with_gap_above(
    bound: int, *, limit: int, ch: _CHClient | None = None
) -> tuple[int, list[GapSource]]:
    """How many active sources assigned to a worker subject, of every org, hold a gap
    between their last two verified turns (`verified_gap_s` of the sync state) above
    `bound` seconds, and `limit` of them in the order of org, namespace and name. On
    ClickHouse one statement: the registry's active assignments select their state rows
    by the state table's sorting key `(org, namespace, state_key)`, so what it reads
    follows the assigned sources and not the rows the state table holds. In Postgres mode
    one statement joins the registry's active assignments to their heads. A source whose
    state holds no gap is left out."""
    if pg.enabled():
        await pg_cursors.require_done(SYNC_STATE_COPY)
        found, gaps = await pg_sources.gap_above(SYNC_STATE_CONSUMER, bound, limit=limit)
        return found, [GapSource(*gap) for gap in gaps]
    rows = await (ch or _default_client()).query_all(
        "SELECT org, namespace, substring(state_key, {start:UInt64}) AS source_name, "
        "JSONExtractUInt(detail, 'verified_gap_s') AS gap, count() OVER () AS found "
        f"FROM {STATE_TABLE} FINAL "
        "WHERE (org, namespace, state_key) IN ("
        "SELECT org, namespace, concat({prefix:String}, name) "
        f"FROM {TABLE} FINAL "
        f"WHERE {_ASSIGNED_WHERE}) "
        "AND JSONExtractUInt(detail, 'verified_gap_s') > {bound:UInt64} "
        "ORDER BY org, namespace, state_key LIMIT {limit:UInt64}",
        params={
            "prefix": STATE_KEY_PREFIX,
            "start": len(STATE_KEY_PREFIX) + 1,
            "bound": bound,
            "limit": limit,
        },
    )
    found = int(rows[0]["found"]) if rows else 0
    return found, [
        GapSource(str(r["org"]), str(r["namespace"]), str(r["source_name"]), int(r["gap"]))
        for r in rows
    ]


def _served_states(served: str) -> str:
    """The sync states of the org's sources whose registry row `served` matches, after a
    statement's own `not_reserved_sql()` and scope terms: `SERVED_ROW` those shown to
    every reader of their namespace, `SERVED_OR_MIRRORED_SLACK_ROW` those and a shared
    Slack source whose copies sit in the namespace's mirror, whose namespace row holds
    only codes and a waiting time, never a channel's id or name, and `SERVED_WORKER_ROW`
    those shown to every reader of their namespace and assigned to a worker subject. The
    state of a removed source stays, so the registry's active row is joined in, and
    `_ACTIVE_NAMESPACE`, which each constant built from this appends, leaves out an
    inactive namespace's. `pg_sources._served` repeats these filters for the Postgres
    reads: a filter changed here changes there too."""
    return f"""
  AND (namespace, state_key) IN (
      SELECT namespace, concat({{prefix:String}}, name)
      FROM {TABLE} FINAL
      WHERE org = {{org:String}} AND active AND {served}
  )"""


# Leaves out an inactive namespace's sources. A constant, so each statement that carries it
# names the registry itself and is held to its mode branch
# (tests/unit/test_moved_access_tables.py).
_ACTIVE_NAMESPACE = """
  AND namespace NOT IN (
      SELECT namespace FROM loom.namespaces FINAL
      WHERE org = {org:String} AND active = false
  )"""
_SERVED_STATES = _served_states(SERVED_ROW) + _ACTIVE_NAMESPACE
# The notice-waiting read's.
_WAITING_STATES = _served_states(SERVED_OR_MIRRORED_SLACK_ROW) + _ACTIVE_NAMESPACE
# The held-partitions read's: the sources assigned to a worker subject.
_SERVED_WORKER_STATES = _served_states(SERVED_WORKER_ROW) + _ACTIVE_NAMESPACE


# A source's sync state whose last turn failed, with `prefix` and `passed` bound: the rule
# the failing-sources list and the totals' failing count both read.
# `pg_sources._FAILING_HEAD` spells it for the Postgres reads.
_FAILING_STATE = (
    "startsWith(state_key, {prefix:String})"
    " AND JSONExtractString(detail, 'status') NOT IN {passed:Array(String)}"
)


# The served sources whose last turn failed, newest failure first, each row with how many
# there are.
def _failing_sources_sql(scope: str) -> str:
    return f"""
SELECT
    namespace,
    substring(state_key, {{start:UInt64}}) AS source_name,
    JSONExtractString(detail, 'status') AS status,
    JSONExtract(detail, '{NO_ACCESS_KEY}', 'Array(String)') AS no_access,
    count() OVER () AS failing
FROM {STATE_TABLE} FINAL
WHERE org = {{org:String}}
  AND {_FAILING_STATE}
  AND {not_reserved_sql()}{scope}{_SERVED_STATES}
ORDER BY JSONExtractString(detail, 'last_synced_at') DESC, namespace, source_name
LIMIT {{limit:UInt64}}
"""


# The served sources whose oldest followed channel waits for its notice since `cutoff` or
# earlier, the longest waiting first, each row with how many there are. The sync turn and a
# confirmation keep `follow_pending_oldest` ({id, name, since}, `since` ISO UTC to the
# second), so text order is time order. A source of private channels keeps `since` alone
# there (`slack_follow.pending_summary`), so its row answers an empty channel id and name.
def _notice_waiting_sql(scope: str) -> str:
    return f"""
SELECT
    namespace,
    substring(state_key, {{start:UInt64}}) AS source_name,
    JSONExtractString(detail, 'follow_pending_oldest', 'id') AS channel_id,
    JSONExtractString(detail, 'follow_pending_oldest', 'name') AS channel_name,
    JSONExtractString(detail, 'follow_pending_oldest', 'since') AS waiting_since,
    count() OVER () AS waiting
FROM {STATE_TABLE} FINAL
WHERE org = {{org:String}}
  AND startsWith(state_key, {{prefix:String}})
  AND JSONExtractString(detail, 'follow_pending_oldest', 'since') != ''
  AND JSONExtractString(detail, 'follow_pending_oldest', 'since') <= {{cutoff:String}}
  AND {not_reserved_sql()}{scope}{_WAITING_STATES}
ORDER BY waiting_since, namespace, source_name
LIMIT {{limit:UInt64}}
"""


async def failing_sources(
    org: str,
    *,
    sample: int,
    scope: str,
    scope_params: dict[str, Any],
    ch: _CHClient | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """How many of the org's sources shown to their namespace's readers ended their last
    turn failing, and `sample` of them ({namespace, name, status, no_access}), the latest
    first; `no_access` is the items the turns could not read, as the sync state names them
    (NO_ACCESS_KEY).
    `scope` is a WHERE fragment on `namespace` with its `scope_params`: the collections
    the caller cannot read (`collection_clause`), `""` only for a caller that reads
    every one. In Postgres mode one statement joins the registry to the namespace heads
    and the sync heads."""
    if pg.enabled():
        return await _pg_failing_sources(org, sample, scope, scope_params)
    rows = await (ch or _default_client()).query_all(
        _failing_sources_sql(scope),
        params={
            **scope_params,
            "org": org,
            "prefix": STATE_KEY_PREFIX,
            "start": len(STATE_KEY_PREFIX) + 1,
            "passed": list(PASSED_STATUSES),
            "limit": sample,
        },
    )
    failing = int(rows[0]["failing"]) if rows else 0
    return failing, [
        {
            "namespace": str(r["namespace"]),
            "name": str(r["source_name"]),
            "status": str(r["status"]),
            "no_access": [str(n) for n in r["no_access"]],
        }
        for r in rows
    ]


async def _pg_failing_sources(
    org: str, sample: int, scope: str, scope_params: dict[str, Any]
) -> tuple[int, list[dict[str, Any]]]:
    await pg_cursors.require_done(SYNC_STATE_COPY)
    return await pg_sources.failing_sources(
        org,
        SYNC_STATE_CONSUMER,
        readable=_pg_readable(scope, scope_params),
        passed=PASSED_STATUSES,
        limit=sample,
    )


def _pg_readable(scope: str, scope_params: dict[str, Any]) -> dict[str, Any] | None:
    """The collections a Postgres read of the registry keeps: the Postgres statement
    spells `collection_clause`'s scope again from its two parameters, and any other scope
    refuses rather than reading past it. None for a caller that reads every one."""
    if not scope:
        return None
    if scope_params.keys() != {"col_prefix", "col_readable"}:
        raise ValueError("a registry read takes collection_clause's scope alone")
    return scope_params


class OrgScope(pg.Scope, Protocol):
    """A caller's org scope over `namespace` (`server.auth.context.OrgScopeFilter`): its
    ClickHouse filter and parameters, beside the same filter as Postgres terms."""

    @property
    def where(self) -> str: ...

    @property
    def params(self) -> Mapping[str, Any]: ...


# An org's active sources but for a mirror's and an inactive namespace's: what a page and
# its totals read, before the caller's scope terms, on the sorting key's prefix `(org,
# namespace, name)`. `pg_sources._ORG_ROWS` holds the same filters.
_ORG_SOURCES = f"""org = {{org:String}} AND active
  AND {not_reserved_sql()}{_ACTIVE_NAMESPACE}"""


# Those sources in the namespaces `scope` admits past a (namespace, name) key, in that
# order, of the kinds bound as `kinds` when `kinds` is set, so a page costs one range read
# whatever the org's size.
def _org_page_sql(scope: str, *, kinds: bool) -> str:
    kind = f"\n  AND {WIRE_KIND} IN {{kinds:Array(String)}}" if kinds else ""
    return f"""
SELECT {_COLUMNS}
FROM {TABLE} FINAL
WHERE {_ORG_SOURCES}{scope}
  AND (namespace, name) > ({{after_ns:String}}, {{after_name:String}}){kind}
ORDER BY namespace, name
LIMIT {{limit:UInt32}}
"""


# How many of those sources `scope` admits, and how many of them are shown to every reader
# of their namespace and ended their last turn failing (`_FAILING_STATE`), in one read of
# the registry: the failing sync states are a set.
def _org_totals_sql(scope: str) -> str:
    return f"""
SELECT
    count() AS sources,
    countIf(
        {SERVED_ROW}
        AND (namespace, concat({{prefix:String}}, name)) IN (
            SELECT namespace, state_key
            FROM {STATE_TABLE} FINAL
            WHERE org = {{org:String}} AND {_FAILING_STATE}
        )
    ) AS failing
FROM {TABLE} FINAL
WHERE {_ORG_SOURCES}{scope}
"""


async def org_sources_page(
    org: str,
    scope: OrgScope,
    after: tuple[str, str],
    *,
    limit: int,
    kinds: Sequence[str] | None = None,
    ch: _CHClient | None = None,
) -> list[KnowledgeSource]:
    """A page of the org's active sources in the namespaces `scope` admits (a
    `resolve_org_scope` filter on `namespace`), `limit` at most, ordered by (namespace,
    name) after `after`; ("", "") starts at the first. With `kinds`, only sources whose
    listed kind (`domain.wire_kind`) is one of them. Every mirror is out of every scope;
    an inactive namespace's sources are left out."""
    if pg.enabled():
        rows = await pg_sources.org_page(org, scope, after, limit=limit, kinds=kinds)
        return [_source(r) for r in rows]
    found = await (ch or _default_client()).query_all(
        _org_page_sql(scope.where, kinds=bool(kinds)),
        params={
            **scope.params,
            "org": org,
            "after_ns": after[0],
            "after_name": after[1],
            "limit": limit,
            **({"kinds": list(kinds)} if kinds else {}),
        },
    )
    return [_source(r) for r in found]


class OrgTotals(NamedTuple):
    # The org's active sources in the scope, on every page together.
    sources: int
    # Of those shown to every reader of their namespace, the ones whose last turn failed.
    failing: int


async def org_sources_totals(
    org: str, scope: OrgScope, *, ch: _CHClient | None = None
) -> OrgTotals:
    """The totals of every page `org_sources_page` lists under `scope`, whatever their
    kinds: the sources, and those `failing_sources` counts among them. In Postgres mode one
    statement joins the registry to the sync heads, the scope's terms on the registry."""
    if pg.enabled():
        await pg_cursors.require_done(SYNC_STATE_COPY)
        return OrgTotals(
            *await pg_sources.org_totals(org, SYNC_STATE_CONSUMER, scope, passed=PASSED_STATUSES)
        )
    rows = await (ch or _default_client()).query_all(
        _org_totals_sql(scope.where),
        params={
            **scope.params,
            "org": org,
            "prefix": STATE_KEY_PREFIX,
            "passed": list(PASSED_STATUSES),
        },
    )
    # An ungrouped count answers one row.
    return OrgTotals(int(rows[0]["sources"]), int(rows[0]["failing"]))


# The served sources assigned to a worker subject whose share guard holds the absences
# of a partition, the latest turn first (the stamp a worker's turn ends with), each row
# with how many partitions they hold.
def _held_partitions_sql(scope: str) -> str:
    return f"""
SELECT
    namespace,
    substring(state_key, {{start:UInt64}}) AS source_name,
    JSONExtractRaw(detail, 'held_partitions') AS held,
    sum(JSONLength(detail, 'held_partitions')) OVER () AS partitions
FROM {STATE_TABLE} FINAL
WHERE org = {{org:String}}
  AND startsWith(state_key, {{prefix:String}})
  AND JSONExtractUInt(detail, 'absent_held') > 0
  AND JSONLength(detail, 'held_partitions') > 0
  AND {not_reserved_sql()}{scope}{_SERVED_WORKER_STATES}
ORDER BY JSONExtractString(detail, 'turn_ended_at') DESC, namespace, source_name
LIMIT {{limit:UInt64}}
"""


def _held_groups(raw: str) -> dict[str, tuple[int, int]]:
    """The held groups of a sync state's `held_partitions` JSON text."""
    return schedule.held_partitions(json_object(raw))


def _held_sample(
    rows: list[tuple[str, str, dict[str, tuple[int, int]]]], sample: int
) -> list[dict[str, Any]]:
    """`sample` of the partitions the sources `rows` ((namespace, name, held groups))
    hold, in the rows' order and each source's by partition name."""
    found = [
        {"namespace": namespace, "name": name, **record}
        for namespace, name, held in rows
        for record in schedule.held_records(held)
    ]
    return found[:sample]


async def held_partition_sources(
    org: str,
    *,
    sample: int,
    scope: str,
    scope_params: dict[str, Any],
    ch: _CHClient | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """How many partitions the share guard holds across the org's sources assigned to a
    worker subject and shown to their namespace's readers, and `sample` of them
    ({namespace, name, partition, absent, copies}), the latest turn first. `scope` and
    `scope_params` as `failing_sources` takes them. In Postgres mode one statement joins
    the registry to the namespace heads and the sync heads, in namespace and name order,
    and the held maps and the turns' end stamps are read here."""
    if pg.enabled():
        await pg_cursors.require_done(SYNC_STATE_COPY)
        heads = await pg_sources.held_partition_sources(
            org, SYNC_STATE_CONSUMER, readable=_pg_readable(scope, scope_params)
        )
        states = [(namespace, name, json_object(detail)) for namespace, name, detail in heads]
        # A stable sort: the latest turn first, and the statement's order within a stamp.
        states.sort(key=lambda state: str(state[2].get("turn_ended_at") or ""), reverse=True)
        rows = [
            (namespace, name, held)
            for namespace, name, detail in states
            if (held := schedule.held_shown(detail))
        ]
        return sum(len(held) for _, _, held in rows), _held_sample(rows, sample)
    found = await (ch or _default_client()).query_all(
        _held_partitions_sql(scope),
        params={
            **scope_params,
            "org": org,
            "prefix": STATE_KEY_PREFIX,
            "start": len(STATE_KEY_PREFIX) + 1,
            "limit": sample,
        },
    )
    partitions = int(found[0]["partitions"]) if found else 0
    rows = [
        (str(r["namespace"]), str(r["source_name"]), _held_groups(str(r["held"]))) for r in found
    ]
    return partitions, _held_sample(rows, sample)


async def notice_waiting_sources(
    org: str,
    *,
    sample: int,
    cutoff: str,
    scope: str,
    scope_params: dict[str, Any],
    ch: _CHClient | None = None,
) -> tuple[int, list[dict[str, str]]]:
    """How many of the org's sources shown to their namespace's readers have a followed
    channel waiting for its notice since `cutoff` (ISO UTC to the second) or earlier, and
    `sample` of them ({namespace, name, channel_id, channel_name, waiting_since}, the
    channel the one waiting longest), the longest waiting first. `scope` and
    `scope_params` as `failing_sources` takes them."""
    if pg.enabled():
        await pg_cursors.require_done(SYNC_STATE_COPY)
        return await pg_sources.notice_waiting_sources(
            org,
            SYNC_STATE_CONSUMER,
            readable=_pg_readable(scope, scope_params),
            cutoff=cutoff,
            limit=sample,
        )
    rows = await (ch or _default_client()).query_all(
        _notice_waiting_sql(scope),
        params={
            **scope_params,
            "org": org,
            "prefix": STATE_KEY_PREFIX,
            "start": len(STATE_KEY_PREFIX) + 1,
            "cutoff": cutoff,
            "limit": sample,
        },
    )
    waiting = int(rows[0]["waiting"]) if rows else 0
    return waiting, [
        {
            "namespace": str(r["namespace"]),
            "name": str(r["source_name"]),
            "channel_id": str(r["channel_id"]),
            "channel_name": str(r["channel_name"]),
            "waiting_since": str(r["waiting_since"]),
        }
        for r in rows
    ]


async def write_state(
    org: str,
    namespace: str,
    name: str,
    *,
    source_id: str,
    state_value: str,
    detail: dict[str, Any],
    ch: _CHClient | None = None,
) -> None:
    """Write the source's sync state; `source_id` is the registry source it is written
    for, held by the caller under the namespace's sources lease. On ClickHouse a new full
    version row, its version the column's DEFAULT, the ClickHouse servers' clocks, like the
    registry's; every writer of the `knowledge_source:*` keys leaves it out, and their rows
    stay ordered while those clocks differ by less than the lease's handoff between writes.
    In Postgres mode the head and its members (`state_row`), the last commit under the lease
    being the latest."""
    if pg.enabled():
        await pg_cursors.require_done(SYNC_STATE_COPY)
        row = state_row(source_id, state_value, detail)
        await pg_cursors.put(org, SYNC_STATE_CONSUMER, namespace, name, row)
        return
    await (ch or _default_client()).insert(
        STATE_TABLE,
        [
            {
                "org": org,
                "namespace": namespace,
                "state_key": state_key(name),
                "state_value": state_value,
                "detail": json.dumps(detail, sort_keys=True),
                "updated_at": naive_utc_now_seconds(),
            }
        ],
    )


async def read_backfill_state(
    org: str, namespace: str, key: str, *, ch: _CHClient | None = None
) -> dict[str, Any]:
    """The turn backfill's state of one source (`domain.backfill_state_at`); {} when it
    has none. A ClickHouse row under either storage authority."""
    row = await (ch or _default_client()).query_one(
        f"SELECT detail FROM {STATE_TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND state_key = {key:String}",
        params={"org": org, "ns": namespace, "key": key},
    )
    return json_object(str((row or {}).get("detail") or ""))


async def write_backfill_state(
    org: str, namespace: str, key: str, detail: dict[str, Any], *, ch: _CHClient | None = None
) -> None:
    """A new full version of a keyed state row: a source's turn backfill state, whose one
    writer holds the source's turn lease; a card owner's catalogue state
    (`catalog_tags:<source id>` or `catalog_tags:repo:<repository>`, through
    `catalog.write_owner_state`), whose one writer holds the owner's lease
    (`catalog_tags.Owner.lease`); or a re-derivation row
    (`server.knowledge.app.item_derive`): a source's lap state, whose one writer holds
    the source's turn lease, a namespace admin's cancel or resume, which
    `knowledge.source.update` writes with no lease into a row of its own, and an org's
    alias catch-up rows, which the pass writes."""
    await (ch or _default_client()).insert(
        STATE_TABLE,
        [
            {
                "org": org,
                "namespace": namespace,
                "state_key": key,
                "state_value": "",
                "detail": json.dumps(detail, sort_keys=True),
                "updated_at": naive_utc_now_seconds(),
            }
        ],
    )


async def sources_changed_since(
    after: datetime, *, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """The active sources whose registry row, exclusion list or sync row (under its name,
    or under its mirror and id) ClickHouse wrote at or after `after`, by org, namespace and
    name: what a Postgres restore to before then may have lost the full request of. In
    Postgres mode the registry row and the exclusion list are in Postgres and rewind with
    the restore, so only the ClickHouse sync rows written since name the sources, which
    Postgres then answers."""
    if pg.enabled():
        names, ids = await _state_written_since(after, ch)
        return [_source(r) for r in await pg_sources.active_by(names, ids)]
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE active AND ("
            "updated_at >= {after:DateTime} "
            "OR (org, namespace, concat({lists:String}, name)) IN ("
            f"SELECT org, namespace, state_key FROM {STATE_TABLE} FINAL "
            "WHERE startsWith(state_key, {lists:String}) AND updated_at >= {after:DateTime}) "
            "OR (org, namespace, concat({states:String}, name)) IN ("
            f"SELECT org, namespace, state_key FROM {STATE_TABLE} FINAL "
            "WHERE startsWith(state_key, {states:String}) AND updated_at >= {after:DateTime}) "
            "OR (org, concat({states:String}, toString(source_id))) IN ("
            f"SELECT org, state_key FROM {STATE_TABLE} FINAL "
            "WHERE startsWith(state_key, {states:String}) AND updated_at >= {after:DateTime})"
            ") ORDER BY org, namespace, name",
            params={
                "after": to_naive_utc(after),
                "lists": EXCLUSIONS_PREFIX,
                "states": STATE_KEY_PREFIX,
            },
        )
    return [_source(r) for r in rows]


async def _state_written_since(
    after: datetime, ch: _CHClient | None
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str]]]:
    """The sources named by a sync row ClickHouse wrote at or after `after`: (org,
    namespace, name) by a row under its name, and (org, source id) by a row under its
    mirror and id."""
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT org, namespace, state_key FROM {STATE_TABLE} FINAL "
            "WHERE startsWith(state_key, {states:String}) AND updated_at >= {after:DateTime}",
            params={"after": to_naive_utc(after), "states": STATE_KEY_PREFIX},
        )
    names: list[tuple[str, str, str]] = []
    ids: list[tuple[str, str]] = []
    for r in rows:
        org, namespace, key = str(r["org"]), str(r["namespace"]), str(r["state_key"])
        names.append((org, namespace, key.removeprefix(STATE_KEY_PREFIX)))
        ids.append((org, key.removeprefix(STATE_KEY_PREFIX)))
    return names, ids


async def source_documents(
    org: str, namespace: str, tag: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The live documents the sync wrote under `tag` (`domain.home`), newest first, at
    most DOCUMENTS_LIMIT, each with the class it stores ('' for none).
    A tag filter over the namespace's key prefix: `metadata` is a JSON string
    the table's key does not cover. The read scans the namespace by name, so it holds the
    request's store figures back where the org may hold a labelled row
    (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    rows = await (ch or _default_client()).query_all(
        "SELECT source_uri, title, tags, source_class, "
        "JSONExtractString(metadata, 'source_revision') AS source_revision, "
        "JSONExtractString(metadata, 'source_document_id') AS document_id, "
        "JSONExtractString(metadata, 'source_modified_at') AS source_modified_at, ingested_at "
        "FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND has(tags, {tag:String}) "
        "AND actor = {actor:String} AND superseded_at IS NULL "
        "ORDER BY ingested_at DESC, source_uri "
        f"LIMIT {DOCUMENTS_LIMIT}",
        params={"org": org, "ns": namespace, "tag": tag, "actor": SYNC_WORKER_ACTOR},
    )
    return [dict(r) for r in rows]


async def sample_source_uris(
    org: str,
    namespace: str,
    tag: str,
    n: int,
    *,
    labels: label_scope.LabelScope | None = None,
    ch: _CHClient | None = None,
) -> list[str]:
    """At most `n` addresses of the live documents the sync wrote under `tag`, by the hash
    of the address: a stable sample of the source's items, whatever their age, drawn
    among the copies `labels` admits, a scope over `namespace` alone and the caller's
    label scope of it when none is given, so a copy that scope leaves out takes none of
    the `n` places. The read scans the namespace by its names, so it holds the request's
    store figures back by that scope (`request_work.withhold_store_parts_under`)."""
    params: dict[str, Any] = {"org": org, "tag": tag, "actor": SYNC_WORKER_ACTOR, "n": n}
    if labels is None:
        labels = await label_scope.scope(org, [namespace])
    elif labels.targets != (namespace,):
        raise ValueError("a sample takes a label scope over its namespace alone")
    await request_work.withhold_store_parts_under(org, labels)
    names = label_scope.namespaces_sql(labels, params)
    rows = await (ch or _default_client()).query_all(
        "SELECT source_uri FROM loom.documents FINAL "
        f"WHERE org = {{org:String}} AND {names} AND has(tags, {{tag:String}}) "
        "AND actor = {actor:String} AND superseded_at IS NULL "
        "ORDER BY cityHash64(source_uri), source_uri LIMIT {n:UInt32}",
        params=params,
    )
    return [str(r["source_uri"]) for r in rows]


async def copies_at(
    org: str, namespace: str, tag: str, uris: list[str], *, ch: _CHClient | None = None
) -> dict[str, bool]:
    """Which of `uris` hold a live document the sync wrote under `tag`, every one asked
    for however many the namespace holds, each with whether its metadata names the
    host's document (`source_document_id`), which a search hit's `synced_from` needs."""
    if not uris:
        return {}
    rows = await (ch or _default_client()).query_all(
        "SELECT source_uri, JSONExtractString(metadata, 'source_document_id') != '' AS named "
        "FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND source_uri IN {uris:Array(String)} AND has(tags, {tag:String}) "
        "AND actor = {actor:String} AND superseded_at IS NULL "
        "LIMIT {limit:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "uris": sorted(set(uris)),
            "tag": tag,
            "actor": SYNC_WORKER_ACTOR,
            "limit": len(set(uris)),
        },
    )
    return {str(r["source_uri"]): bool(r["named"]) for r in rows}


class NamedCopy(NamedTuple):
    """A live copy `copies_named` finds: its title, the host's document id ('' for a copy
    whose metadata names none), and whether it carries a label column (a label set or a
    removal entry), so that a reader of its namespace may be one it is not served to."""

    title: str
    document_id: str
    labelled: bool


async def copies_named(
    org: str,
    namespace: str,
    uris: list[str],
    *,
    tag: str = "",
    prefix: str = "",
    scope: label_scope.LabelScope | None,
    ch: _CHClient | None = None,
) -> dict[str, NamedCopy]:
    """{address: copy} of the live documents the sync wrote at `uris` that are one
    source's own (`_named_copy_rows`). A copy the request's label scope `scope` leaves out
    (`label_scope.admits`) is left out, as an address with no copy; None keeps every copy,
    for a caller that acts on each whatever a reader may see (a retention plan), and for a
    mirrored source's exclusion, whose mirror copies carry no label column."""
    rows = await _named_copy_rows(org, namespace, uris, tag=tag, prefix=prefix, ch=ch)
    return {
        str(r["source_uri"]): NamedCopy(
            str(r.get("title") or ""),
            str(r.get("document_id") or ""),
            labelled=bool(r.get("label_set_id") or r.get("reach_removed")),
        )
        for r in rows
        if scope is None or label_scope.admits({**r, "namespace": namespace}, scope)
    }


async def _named_copy_rows(
    org: str, namespace: str, uris: list[str], *, tag: str, prefix: str, ch: _CHClient | None
) -> list[dict[str, Any]]:
    """The rows of the live documents the sync wrote at `uris` that are one source's own:
    under `tag` for a source whose documents carry its tag (`domain.home`), inside the key
    range `prefix` for an assigned source (`assigned_prefix`), each with its title, the
    host's document id ('' for none) and its label columns. Points of the documents'
    sorting key inside `(org, namespace)`; no document's text is read."""
    if not uris:
        return []
    return await (ch or _default_client()).query_all(
        "SELECT source_uri, title, "
        "JSONExtractString(metadata, 'source_document_id') AS document_id, "
        "label_set_id, reach_removed "
        "FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND source_uri IN {uris:Array(String)} AND startsWith(source_uri, {prefix:String}) "
        "AND ({tag:String} = '' OR has(tags, {tag:String})) "
        "AND actor = {actor:String} AND superseded_at IS NULL "
        "LIMIT {limit:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "uris": sorted(set(uris)),
            "prefix": prefix,
            "tag": tag,
            "actor": SYNC_WORKER_ACTOR,
            "limit": len(set(uris)),
        },
    )


# A reference definition whose destination is a picture's bytes, as a native
# document's raw export holds it (`convert.exported_markdown` removes them).
_INLINE_PICTURE = r"(?m)^ {0,3}\[[^\]\n]+\]:[ \t]*<?data:"


async def every_copy(
    org: str, namespace: str, tag: str, *, pictures: bool = False, ch: _CHClient | None = None
) -> list[dict[str, str]]:
    """Every live document the sync wrote under `tag`, as `source_revisions` reads
    them, each with `searchable` ("1" or "") saying whether its chunks are live and its
    permission list (`access_json`): one read where a turn needs the searchable copies
    and every copy. With `pictures`, also whether the stored text still holds a picture's
    bytes as a reference definition (`inline_pictures`, "1" or ""), as a native document
    stored by an earlier conversion does, and the SHA-256 of the stored text
    (`stored_content_sha256`) and, for a copy that quotes pages after its text, the hash
    of its own text its sections record (`stored_item_sha256`, `Sections.item_for`): that
    reads every document's text, so only a full listing asks; the hashes are read only
    for a flagged copy."""
    return await _revisions(org, namespace, tag, searchable="flag", pictures=pictures, ch=ch)


async def source_revisions(
    org: str,
    namespace: str,
    tag: str,
    *,
    searchable_only: bool = True,
    ch: _CHClient | None = None,
) -> list[dict[str, str]]:
    """Each live document the sync wrote under `tag` (`domain.home`): its address, the
    store's file id it came from, the revision stamp of the ingested copy, and for a kind
    that keeps them (else "") when the copy was read (`read_at`), the exact hash of what
    was written (`text_sha256`) and the archive import job that wrote it (`import_job`),
    and for a tracker copy its team or data set (`source_container`) and an issue's comment
    count (`comment_count`, '0' for any other copy). A tag filter over
    the namespace's key prefix like `source_documents`, read in pages of addresses
    (`_revisions`), so no document is left out.

    With `searchable_only`, only a document whose chunks are live counts: a write cut
    between its document row and its chunks leaves a version nobody can search, and
    its revision must not let the next turn skip the file. Its chunks are those of its
    version or of its revision, since a rewrite of the row alone (a new list, a
    metadata edit) keeps the revision and its chunks. Without it every live document
    counts, which is what removal needs."""
    searchable: Searchable = "only" if searchable_only else "ignore"
    return await _revisions(org, namespace, tag, searchable=searchable, pictures=False, ch=ch)


# The live copies the sync wrote under one source's tag.
_TAGGED_COPIES = (
    "WHERE org = {org:String} AND namespace = {ns:String} AND has(tags, {tag:String}) "
    "AND actor = {actor:String} AND superseded_at IS NULL"
)
# A tracker copy's team, or the data set it came from (`source_fields.SOURCE_CONTAINER`).
_CONTAINER = "JSONExtractString(metadata, 'source_container')"
# The addresses of one page of `_revisions` or `revalidation_page`, and of one batch of
# `revisions_at`.
_PAGE_RANGE = "source_uri > {after:String} AND source_uri <= {last:String}"
_LISTED = "source_uri IN (SELECT source_uri FROM listed)"
# The copies of the store's files `copies_of_files` names.
_FILES = "JSONExtractString(metadata, 'ingested_from') IN (SELECT file_id FROM files)"
# A read in key order stops near its LIMIT only in blocks of one granule of
# loom.documents (index_granularity 64) and without buffering: by default each part's
# first block runs to max_block_size rows, and buffering reads further ahead.
IN_ORDER = {"max_block_size": 64, "read_in_order_use_buffering": 0}


def _revision_params(org: str, namespace: str, tag: str, pictures: bool) -> dict[str, Any]:
    return {
        "org": org,
        "ns": namespace,
        "tag": tag,
        "actor": SYNC_WORKER_ACTOR,
        **({"pic": _INLINE_PICTURE} if pictures else {}),
    }


async def page_addresses(
    org: str, namespace: str, tag: str, after: str, page: int, *, ch: _CHClient | None = None
) -> list[str]:
    """The next `page` addresses past `after` that hold a copy the sync wrote under
    `tag`, in address order. Without FINAL, in key order, so the read stops after the
    page: a retired copy's older row may still name an address, which only moves the
    page's end, and the caller reads the page's copies under FINAL."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT source_uri FROM loom.documents {_TAGGED_COPIES} "
        "AND source_uri > {after:String} ORDER BY source_uri LIMIT {page:UInt32}",
        params={**_revision_params(org, namespace, tag, False), "after": after, "page": page},
        settings=IN_ORDER,
    )
    return [str(r["source_uri"]) for r in rows]


async def upload_addresses(
    org: str, namespace: str, after: str, page: int, *, ch: _CHClient | None = None
) -> list[str]:
    """The next `page` addresses past `after` of the namespace's live uploads
    (`mining.is_upload`: no `source:` tag, and no writer of its own documents), in address
    order. Read as `page_addresses` is: an older row may name an address the caller then
    reads as removed or as a source's under FINAL."""
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT source_uri FROM loom.documents "
        "WHERE org = {org:String} AND namespace = {ns:String} AND superseded_at IS NULL "
        "AND NOT arrayExists(t -> startsWith(t, {prefix:String}), tags) "
        "AND actor NOT IN {owners:Array(String)} "
        "AND source_uri > {after:String} ORDER BY source_uri LIMIT {page:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "prefix": SOURCE_TAG_PREFIX,
            "owners": list(SOURCE_ACTORS),
            "after": after,
            "page": page,
        },
        settings=IN_ORDER,
    )
    return [str(r["source_uri"]) for r in rows]


async def _revisions(
    org: str,
    namespace: str,
    tag: str,
    *,
    searchable: Searchable,
    pictures: bool,
    ch: _CHClient | None,
) -> list[dict[str, str]]:
    """`source_revisions` and `every_copy`, in address order, a page of at most
    `REVISIONS_PAGE` addresses at a time. A page is three statements: its addresses
    (`page_addresses`), its copies in the closed range (after, last] under FINAL, and,
    unless `ignore`, the live chunk keys of the same range. Each reads its own range, so
    the read is linear in the copies and their chunks. With `pictures` the page's copies
    are read in ranges of `PICTURES_PAGE` addresses, so no statement reads the text of
    more copies than that.

    A copy retired between the first statement and the second is left out; one whose
    chunks are retired between the second and the third reads as not searchable, so the
    next turn fetches it again. Decision statements: the answer decides what is absent,
    the room left and what is unchanged."""
    client = ch or _default_client()
    params = _revision_params(org, namespace, tag, pictures)
    step = PICTURES_PAGE if pictures else REVISIONS_PAGE
    found: list[dict[str, str]] = []
    after = ""
    with decision_reads():
        while uris := await page_addresses(org, namespace, tag, after, REVISIONS_PAGE, ch=client):
            rows: list[dict[str, Any]] = []
            start = after
            # The ranges' last addresses: every `step`th of the page, and the page's last.
            for last in [*uris[step - 1 : -1 : step], uris[-1]]:
                part = params | {"after": start, "last": last}
                rows += await _copy_rows(
                    client, _PAGE_RANGE, part, access=searchable == "flag", pictures=pictures
                )
                start = last
            page = params | {"after": after, "last": uris[-1]}
            found += await _with_liveness(client, rows, _PAGE_RANGE, page, searchable)
            if len(uris) < REVISIONS_PAGE:
                break
            after = uris[-1]
    return found


async def revalidation_page(
    org: str, namespace: str, tag: str, after: str, limit: int, *, ch: _CHClient | None = None
) -> tuple[list[dict[str, Any]], str]:
    """One page of the live copies the sync wrote under `tag` (`domain.home`), in address
    order past `after`, at most `limit`: each copy's address, when its live version was
    written and its metadata (which holds its item id, revision and link), never its text;
    and the page's last address, '' when no address past `after` holds a copy. Two
    statements: the page's addresses (`page_addresses`), then the copies of the closed
    range (after, last] under FINAL, so neither reads past the page. A copy retired
    between the two is left out, so a page may hold fewer rows than addresses, or none,
    while its last address still moves the reader past them. Decision statements: the
    page decides which copies are re-read and where the reader's cursor moves."""
    client = ch or _default_client()
    with decision_reads():
        uris = await page_addresses(org, namespace, tag, after, limit, ch=client)
        if not uris:
            return [], ""
        rows = await client.query_all(
            "SELECT source_uri, ingested_at, metadata "
            f"FROM loom.documents FINAL {_TAGGED_COPIES} AND {_PAGE_RANGE} ORDER BY source_uri",
            params={
                **_revision_params(org, namespace, tag, False),
                "after": after,
                "last": uris[-1],
            },
        )
    return rows, uris[-1]


async def revisions_at(
    org: str,
    namespace: str,
    tag: str,
    uris: Collection[str],
    *,
    access: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, str]]:
    """The searchable copies at `uris` alone, as `source_revisions` answers them, with
    `access` each with its permission list (`access_json`), two statements per
    `REVISIONS_PAGE` of them: the copies, and their live chunk keys. The addresses travel
    as the external table `listed`, so no form field bounds them and the statement's text
    in `system.query_log` holds none."""
    client = ch or _default_client()
    params = _revision_params(org, namespace, tag, False)
    wanted = sorted(set(uris))
    found: list[dict[str, str]] = []
    with decision_reads():
        for i in range(0, len(wanted), REVISIONS_PAGE):
            listed = _external("listed", "source_uri", wanted[i : i + REVISIONS_PAGE])
            rows = await _copy_rows(
                client, _LISTED, params, access=access, pictures=False, listed=listed
            )
            found += await _with_liveness(client, rows, _LISTED, params, "only", listed)
    return found


async def copies_of_files(
    org: str,
    namespace: str,
    tag: str,
    file_ids: Collection[str],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, str]]:
    """The searchable copies of the store's `file_ids` (the item each was ingested from), as
    `revisions_at` answers them, for a caller that knows a file by its id alone: two
    statements per `REVISIONS_PAGE` ids, the copies by id and their live chunk keys by
    address. The ids travel as the external table `files`, as `revisions_at`'s addresses
    do."""
    client = ch or _default_client()
    params = _revision_params(org, namespace, tag, False)
    wanted = sorted(set(file_ids))
    found: list[dict[str, str]] = []
    with decision_reads():
        for i in range(0, len(wanted), REVISIONS_PAGE):
            ids = _external("files", "file_id", wanted[i : i + REVISIONS_PAGE])
            rows = await _copy_rows(
                client, _FILES, params, access=False, pictures=False, listed=ids
            )
            if rows:
                at = _external("listed", "source_uri", sorted({r["source_uri"] for r in rows}))
                found += await _with_liveness(client, rows, _LISTED, params, "only", at)
    return found


def _external(name: str, column: str, values: list[str]) -> ExternalData:
    """`values` as the external table `name` of one String `column`."""
    return ExternalData(
        file_name=name,
        data="\n".join(json.dumps({column: v}) for v in values).encode(),
        fmt="JSONEachRow",
        structure=[f"{column} String"],
    )


async def copy_titles(
    org: str, namespace: str, tag: str, item_ids: Collection[str], *, ch: _CHClient | None = None
) -> dict[str, str]:
    """The title of the live copy the sync wrote under `tag` of each of `item_ids` (its
    metadata `ingested_from`), by item id; an item with no copy, or whose copy the caller's
    label scope leaves out, is left out. One statement over the documents' key prefix; the
    caller bounds the ids. Shown to a person, so not a decision statement."""
    if not item_ids:
        return {}
    params: dict[str, Any] = {
        "org": org,
        "tag": tag,
        "actor": SYNC_WORKER_ACTOR,
        "ids": sorted(item_ids),
    }
    names = await label_scope.where(params, org=org, targets=[namespace])
    rows = await (ch or _default_client()).query_all(
        "SELECT JSONExtractString(metadata, 'ingested_from') AS item_id, any(title) AS title "
        f"FROM loom.documents FINAL WHERE org = {{org:String}} AND {names} "
        "AND has(tags, {tag:String}) AND actor = {actor:String} AND superseded_at IS NULL "
        "AND JSONExtractString(metadata, 'ingested_from') IN {ids:Array(String)} "
        "GROUP BY item_id",
        params=params,
    )
    return {str(r["item_id"]): str(r["title"] or "") for r in rows}


async def summary_orphans(
    org: str, namespace: str, tag: str, *, limit: int, ch: _CHClient | None = None
) -> list[str]:
    """The addresses of the live meeting summaries the sync wrote under `tag` whose
    transcript address (`source_transcript_uri`) holds no live copy the sync wrote under
    it, in address order, at most `limit`. Both reads filter on the documents' key prefix
    and the source's tag. Decision statement: the answer is retired."""
    with decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT source_uri FROM loom.documents FINAL {_TAGGED_COPIES} "
            "AND JSONExtractString(metadata, 'ingested_format') = {summary:String} "
            "AND JSONExtractString(metadata, 'source_transcript_uri') NOT IN ("
            f"SELECT source_uri FROM loom.documents FINAL {_TAGGED_COPIES}) "
            "ORDER BY source_uri LIMIT {limit:UInt32}",
            params={
                **_revision_params(org, namespace, tag, False),
                "summary": SUMMARY_FORMAT,
                "limit": limit,
            },
        )
    return [str(r["source_uri"]) for r in rows]


async def summaries_moved(
    org: str,
    namespace: str,
    tag: str,
    *,
    after: tuple[datetime, str] | None,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, str]]:
    """The live meeting summaries the sync wrote under `tag` whose transcript holds a live
    copy at another revision than the one they were built from
    (`source_transcript_revision`): each summary's address, its transcript's, that copy's
    revision and when it was written (`ingested_at`, ISO UTC), the copies written last
    first and then by address, past `after` (the write time and address of the last row
    of a page before), at most `limit`. Both reads filter on the documents' key prefix
    and the source's tag. Decision statement: the answer is judged for retirement."""
    page = (
        "AND (t.ingested_at < {at:DateTime} "
        "OR (t.ingested_at = {at:DateTime} AND s.source_uri > {uri:String})) "
        if after is not None
        else ""
    )
    with decision_reads():
        rows = await (ch or _default_client()).query_all(
            "SELECT s.source_uri AS source_uri, s.transcript_uri AS transcript_uri, "
            "t.revision AS revision, t.ingested_at AS ingested_at FROM ("
            "SELECT source_uri, "
            "JSONExtractString(metadata, 'source_transcript_uri') AS transcript_uri, "
            "JSONExtractString(metadata, 'source_transcript_revision') AS built "
            f"FROM loom.documents FINAL {_TAGGED_COPIES} "
            "AND JSONExtractString(metadata, 'ingested_format') = {summary:String}) AS s "
            "INNER JOIN ("
            f"SELECT source_uri, revision, ingested_at FROM loom.documents FINAL {_TAGGED_COPIES}"
            ") AS t ON t.source_uri = s.transcript_uri "
            f"WHERE toString(t.revision) != s.built {page}"
            "ORDER BY t.ingested_at DESC, s.source_uri LIMIT {limit:UInt32}",
            params={
                **_revision_params(org, namespace, tag, False),
                "summary": SUMMARY_FORMAT,
                "limit": limit,
                **({"at": to_naive_utc(after[0]), "uri": after[1]} if after is not None else {}),
            },
        )
    return [
        {
            "source_uri": str(r["source_uri"]),
            "transcript_uri": str(r["transcript_uri"]),
            "revision": str(r["revision"]),
            "ingested_at": iso_utc_ms(r["ingested_at"]),
        }
        for r in rows
    ]


# not a setting: how long after its text was stored a summary with no live edge is still
# linked. The purge deletes an edge a person ended TOMBSTONE_DAYS after they ended it, so
# past this nothing would tell that link from one that was never written. A live edge to an
# earlier revision tells it at any age: a write that keeps the text keeps the text's time.
RELINK_DAYS = TOMBSTONE_DAYS - 1


async def summaries_unlinked(
    org: str,
    namespace: str,
    tag: str,
    *,
    after: str,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, str]]:
    """The live meeting summaries the sync wrote under `tag` whose `derived_from` link to
    the transcript revision they were built from (`source_transcript_revision`) is missing
    and no one's choice (`recording_copies.link_settled`), while the transcript holds a
    live copy at that revision or a later one: each summary's address, its transcript's
    and that revision (`transcript_revision`), in address order past `after`, at most
    `limit`. One with no live edge is listed only while its text was stored within
    RELINK_DAYS. Each read filters on its table's key prefix. Decision statement: a link is
    written from the answer."""
    summaries = (
        f"FROM loom.documents FINAL {_TAGGED_COPIES} "
        "AND JSONExtractString(metadata, 'ingested_format') = {summary:String} "
        "AND source_uri > {after:String}"
    )
    with decision_reads():
        rows = await (ch or _default_client()).query_all(
            "SELECT s.source_uri AS source_uri, s.transcript_uri AS transcript_uri, "
            "s.built AS built FROM (SELECT source_uri, ingested_at, "
            "JSONExtractString(metadata, 'source_transcript_uri') AS transcript_uri, "
            "toUInt64OrZero(JSONExtractString(metadata, 'source_transcript_revision')) AS built "
            f"{summaries}) AS s INNER JOIN ("
            f"SELECT source_uri, revision FROM loom.documents FINAL {_TAGGED_COPIES}"
            ") AS t ON t.source_uri = s.transcript_uri LEFT JOIN ("
            "SELECT source_uri, countIf(actor NOT IN {passes:Array(String)}) AS chosen, "
            "groupUniqArrayIf((target_namespace, target_uri), tombstoned_at IS NULL) AS linked, "
            "maxIf(target_revision, tombstoned_at IS NULL) AS linked_at "
            "FROM loom.document_links FINAL WHERE org = {org:String} AND namespace = {ns:String} "
            f"AND source_uri IN (SELECT source_uri {summaries}) AND kind = 'derived_from' "
            "GROUP BY source_uri) AS e ON e.source_uri = s.source_uri "
            # A summary with no edge row reads `chosen` and `linked_at` as 0, `linked` as [].
            "WHERE s.built > 0 AND t.revision >= s.built AND e.chosen = 0 "
            "AND arrayAll(x -> x = ({ns:String}, s.transcript_uri), e.linked) "
            "AND e.linked_at < s.built AND (notEmpty(e.linked) "
            "OR s.ingested_at > now() - INTERVAL {days:UInt32} DAY) "
            "ORDER BY s.source_uri LIMIT {limit:UInt32}",
            params={
                **_revision_params(org, namespace, tag, False),
                "summary": SUMMARY_FORMAT,
                "after": after,
                "days": RELINK_DAYS,
                "passes": list(LINK_PASSES),
                "limit": limit,
            },
        )
    return [
        {
            "source_uri": str(r["source_uri"]),
            "transcript_uri": str(r["transcript_uri"]),
            "transcript_revision": str(r["built"]),
        }
        for r in rows
    ]


async def written_by_others(
    org: str, namespace: str, tag: str, uris: Collection[str], *, ch: _CHClient | None = None
) -> set[str]:
    """The addresses among `uris` holding a chunk, of any version, live or superseded, that
    does not carry `tag`: text another writer stored there (a copy another source
    retired, an upload). One statement for each list of addresses a parameter carries."""
    client = ch or _default_client()
    found: set[str] = set()
    with decision_reads():
        for part in ch_params.chunks(sorted(set(uris))):
            rows = await client.query_all(
                "SELECT DISTINCT source_uri FROM loom.chunks"
                " WHERE org = {org:String} AND namespace = {ns:String}"
                " AND source_uri IN {uris:Array(String)} AND NOT has(tags, {tag:String})"
                " LIMIT {n:UInt32}",
                params={"org": org, "ns": namespace, "uris": part, "tag": tag, "n": len(part)},
            )
            found.update(str(r["source_uri"]) for r in rows)
    return found


async def _copy_rows(
    client: _CHClient,
    where: str,
    params: dict[str, Any],
    *,
    access: bool,
    pictures: bool,
    listed: ExternalData | None = None,
) -> list[dict[str, Any]]:
    """The copies at the addresses `where` names, under FINAL, in address order; with
    `access`, each with its permission list."""
    checks = (
        "match(content, {pic:String}) AS inline_pictures, "
        "if(inline_pictures, lower(hex(SHA256(content))), '') AS stored_content_sha256, "
        # A flagged copy's quoted sections and the hash they are bound to, for the hash
        # of the item's own text they record (`stored_item_sha256`).
        "if(inline_pictures, unfurl_json, '') AS stored_unfurl_json, "
        "if(inline_pictures, content_sha256, '') AS row_sha256"
        if pictures
        else "0 AS inline_pictures, '' AS stored_content_sha256"
    )
    # The mirrored, crawled and connected `linear` turns compare a copy's permission list,
    # and a mirrored summary takes its transcript's; outside a mirror it is empty.
    access_json = "access_json, " if access else ""
    return await client.query_all(
        "SELECT source_uri, version, revision, "
        "JSONExtractString(metadata, 'ingested_from') AS file_id, "
        "JSONExtractString(metadata, 'source_revision') AS source_revision, "
        "JSONExtractString(metadata, 'read_at') AS read_at, "
        "JSONExtractString(metadata, 'text_sha256') AS text_sha256, "
        # How the copy was converted.
        "JSONExtractString(metadata, 'ingested_format') AS ingested_format, "
        # A meeting summary's: the revision of the transcript it is built from.
        "JSONExtractString(metadata, 'source_transcript_revision') AS transcript_revision, "
        # A Slack copy's figures (JSON numbers: JSONExtractString would answer '').
        "toString(JSONExtractInt(metadata, 'source_message_count')) AS message_count, "
        "toString(JSONExtractInt(metadata, 'source_reply_count')) AS reply_count, "
        "JSONExtractString(metadata, 'source_last_message_ts') AS last_message_ts, "
        "JSONExtractString(metadata, 'source_first_message_at') AS first_message_at, "
        "JSONExtractString(metadata, 'source_listing_sha256') AS listing_sha256, "
        # The archive import job that wrote the copy; '' for one live sync wrote.
        "JSONExtractString(metadata, 'source_import_job') AS import_job, "
        # When a rolling source's copy was derived; '' for any other copy.
        "JSONExtractString(metadata, 'derived_at') AS derived_at, "
        # A tracker copy's team or data set, and an issue's comment count.
        f"{_CONTAINER} AS source_container, "
        "toString(JSONExtractInt(metadata, 'source_comment_count')) AS comment_count, "
        # The embedded parts a mirrored copy's text holds (`source_fields.PARTS_INLINE_KEY`).
        "JSONExtractString(metadata, 'source_parts_inline') AS parts_inline, "
        # The strip rules that removed text from the copy, joined by commas (no rule id
        # holds one).
        "arrayStringConcat(JSONExtract(metadata, 'stripped_by', 'Array(String)'), ',')"
        " AS stripped_by, "
        # The host's stable id of the item (`source_fields.DOCUMENT_ID_KEY`).
        "JSONExtractString(metadata, 'source_document_id') AS document_id, "
        f"{access_json}{checks} FROM loom.documents FINAL {_TAGGED_COPIES} AND {where} "
        "ORDER BY source_uri",
        params=params,
        external_data=listed,
    )


async def _with_liveness(
    client: _CHClient,
    rows: list[dict[str, Any]],
    where: str,
    params: dict[str, Any],
    searchable: Searchable,
    listed: ExternalData | None = None,
) -> list[dict[str, str]]:
    """The copies `rows` at the addresses `where` names, as `_revisions` answers them;
    unless `ignore`, tested against the live chunk keys of the same addresses."""
    keys: set[tuple[str, str, int]] = set()
    if searchable != "ignore" and rows:
        keys = await _live_chunk_keys(client, where, params, listed)
    found = []
    for r in rows:
        uri, version, revision = str(r["source_uri"]), int(r["version"]), int(r["revision"])
        # The test `has_live_chunks_sql` states, on the keys of the page's live chunks.
        live = (uri, "version", version) in keys or (uri, "revision", revision) in keys
        if searchable == "only" and not live:
            continue
        doc = {
            "source_uri": uri,
            # the copy's revision, which its derivation record names when its links are
            # current (`item_links_write.behind`)
            "revision": str(revision),
            "file_id": str(r.get("file_id") or ""),
            "source_revision": str(r.get("source_revision") or ""),
            "read_at": str(r.get("read_at") or ""),
            "text_sha256": str(r.get("text_sha256") or ""),
            "ingested_format": str(r.get("ingested_format") or ""),
            "transcript_revision": str(r.get("transcript_revision") or ""),
            "message_count": str(r.get("message_count") or "0"),
            "reply_count": str(r.get("reply_count") or "0"),
            "last_message_ts": str(r.get("last_message_ts") or ""),
            "first_message_at": str(r.get("first_message_at") or ""),
            "listing_sha256": str(r.get("listing_sha256") or ""),
            "import_job": str(r.get("import_job") or ""),
            "derived_at": str(r.get("derived_at") or ""),
            "source_container": str(r.get("source_container") or ""),
            "stripped_by": str(r.get("stripped_by") or ""),
            "document_id": str(r.get("document_id") or ""),
            "comment_count": str(r.get("comment_count") or "0"),
            "parts_inline": str(r.get("parts_inline") or ""),
            "inline_pictures": "1" if r.get("inline_pictures") else "",
            "stored_content_sha256": str(r.get("stored_content_sha256") or ""),
            "stored_item_sha256": Sections.item_for(
                str(r.get("stored_unfurl_json") or ""), str(r.get("row_sha256") or "")
            )
            or "",
        }
        if searchable == "flag":
            doc["searchable"] = "1" if live else ""
        if "access_json" in r:  # the read took it (`_copy_rows`)
            doc["access_json"] = str(r["access_json"] or "")
        found.append(doc)
    return found


async def _live_chunk_keys(
    client: _CHClient, where: str, params: dict[str, Any], listed: ExternalData | None
) -> set[tuple[str, str, int]]:
    """(address, "version" or "revision", value) of each live chunk of the source's
    copies at the addresses `where` names (`live_chunk_keys_sql`): the retired
    ingestions are read at those addresses alone too, so a page reads its own range of
    `loom.chunk_supersessions`, not the namespace's."""
    chunks = live_chunk_keys_sql(
        "org = {org:String} AND namespace = {ns:String} AND has(tags, {tag:String}) "
        f"AND {where}",
        live_chunk_sql(namespace="ns", addresses=where),
    )
    keys: set[tuple[str, str, int]] = set()
    for r in await client.query_all(
        f"SELECT DISTINCT * FROM ({chunks})", params=params, external_data=listed
    ):
        kind, value = r["key"]
        keys.add((str(r["source_uri"]), str(kind), int(value)))
    return keys


async def count_documents(
    org: str, namespace: str, tag: str, *, ch: _CHClient | None = None
) -> int:
    """How many live documents the sync wrote under `tag` (`domain.home`). A decision
    statement: the count decides an incremental turn's room for new documents, whether a
    removal left a copy, and whether a recording source's follow candidates are past the
    absent share of its copies (`source_governance._follow_held`). The count scans the
    namespace by name, so it holds the request's store figures back where the org may hold
    a labelled row (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    with decision_reads():
        row = await (ch or _default_client()).query_one(
            f"SELECT count() AS n FROM loom.documents FINAL {_TAGGED_COPIES}",
            params=_revision_params(org, namespace, tag, False),
        )
    return int((row or {}).get("n") or 0)


async def count_items(org: str, namespace: str, tag: str, *, ch: _CHClient | None = None) -> int:
    """How many store items the live documents the sync wrote under `tag` (`domain.home`)
    came from: an item at two addresses, a moved one's held old copy beside its new one,
    counts once. A decision statement: the count decides the unshare bound a page store
    source holds. The count scans the namespace by name, so it holds the request's store
    figures back where the org may hold a labelled row
    (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    with decision_reads():
        row = await (ch or _default_client()).query_one(
            "SELECT uniqExact(JSONExtractString(metadata, 'ingested_from')) AS n "
            f"FROM loom.documents FINAL {_TAGGED_COPIES}",
            params=_revision_params(org, namespace, tag, False),
        )
    return int((row or {}).get("n") or 0)


async def container_counts(
    org: str, namespace: str, tag: str, *, ch: _CHClient | None = None
) -> dict[str, int]:
    """{team or data set: how many live documents} the sync wrote under `tag`, by each
    copy's `source_container` ('' for a copy that names none): one row per container, no
    copy read. A decision statement: the counts decide which of a tracker source's teams
    and data sets still hold copies to remove or retire."""
    with decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT {_CONTAINER} AS container, count() AS n "
            f"FROM loom.documents FINAL {_TAGGED_COPIES} GROUP BY container",
            params=_revision_params(org, namespace, tag, False),
        )
    return {str(r["container"]): int(r["n"]) for r in rows}


async def addresses_in(
    org: str,
    namespace: str,
    tag: str,
    containers: Collection[str],
    *,
    after: str = "",
    limit: int,
    ch: _CHClient | None = None,
) -> list[str]:
    """The first `limit` addresses after `after`, in order, of the live documents the sync
    wrote under `tag` whose `source_container` is one of `containers`. A decision
    statement: the answer is what a tracker source's turn removes or retires."""
    if not containers:
        return []
    with decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT source_uri FROM loom.documents FINAL {_TAGGED_COPIES} "
            f"AND {_CONTAINER} IN {{containers:Array(String)}} "
            "AND source_uri > {after:String} ORDER BY source_uri LIMIT {limit:UInt32}",
            params={
                **_revision_params(org, namespace, tag, False),
                "containers": sorted(set(containers)),
                "after": after,
                "limit": limit,
            },
        )
    return [str(r["source_uri"]) for r in rows]


# An assigned source's live copies: its own key range of the documents table
# (`assigned_prefix`) and the sync's actor. Never the `source:<name>` tag: a source
# assigned again under the name owns no copy of the earlier one, and a document a member
# wrote at a look-alike address is that member's.
_ASSIGNED_COPIES = (
    "FROM loom.documents FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} "
    "AND startsWith(source_uri, {prefix:String}) "
    "AND actor = {actor:String} AND superseded_at IS NULL"
)


async def assigned_copies(
    org: str,
    namespace: str,
    source_id: str,
    after: str,
    limit: int,
    *,
    ch: _CHClient | None = None,
) -> list[str]:
    """The addresses of the live copies the assigned source `source_id` owns, in address
    order past `after`, at most `limit`."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT source_uri {_ASSIGNED_COPIES} AND source_uri > {{after:String}} "
        "ORDER BY source_uri LIMIT {limit:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "prefix": assigned_prefix(source_id),
            "actor": SYNC_WORKER_ACTOR,
            "after": after,
            "limit": limit,
        },
    )
    return [str(r["source_uri"]) for r in rows]


async def sync_copies(
    org: str,
    namespace: str,
    *,
    tag: str = "",
    prefix: str = "",
    since: datetime,
    live: bool = False,
    after: str,
    limit: int,
    ch: _CHClient | None = None,
) -> list[tuple[str, str]]:
    """One page, in address order past `after`, of the (address, doc_id) of one source's
    own copies, as `copies_named` names them: those deleted since `since`, which a restore
    can still bring back, and with `live` the live ones too, every copy a purge reaches.
    Read from each address's newest version, whose writer decides: a document a member
    wrote, at a copy's address or not, is the member's. A decision statement: a short page
    leaves a copy restorable or unpurged. ValueError with neither a tag nor a prefix, which
    would reach every source's copies in the namespace."""
    if not (tag or prefix):
        raise ValueError("a source's copies are named by a tag or an address prefix")
    deleted = "superseded_at >= {since:DateTime}"
    kept = f"(superseded_at IS NULL OR {deleted})" if live else deleted
    with decision_reads():
        rows = await (ch or _default_client()).query_all(
            "SELECT source_uri, toString(doc_id) AS doc_id FROM loom.documents FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND source_uri > {after:String} AND startsWith(source_uri, {prefix:String}) "
            "AND ({tag:String} = '' OR has(tags, {tag:String})) "
            f"AND actor = {{actor:String}} AND {kept} "
            "ORDER BY source_uri LIMIT {limit:UInt32}",
            params={
                "org": org,
                "ns": namespace,
                "after": after,
                "prefix": prefix,
                "tag": tag,
                "actor": SYNC_WORKER_ACTOR,
                "since": since,
                "limit": limit,
            },
        )
    return [(str(r["source_uri"]), str(r["doc_id"])) for r in rows]


# The metadata keys that place a copy in an email thread, and the one that marks a copy
# a mail upload wrote, as `_STORED_COLUMNS` and `_LATER_PART` bind them.
_THREAD_KEYS = {
    "item_type_key": ITEM_TYPE_KEY,
    "part_key": email_thread.PART_KEY,
    "parts_key": email_thread.PARTS_KEY,
    "upload_key": MAIL_UPLOAD_KEY,
}
# The partition a copy was put with, as its metadata names it; '' for none.
_PARTITION = "JSONExtractString(metadata, 'source_partition')"
# What a turn reads of a copy: its address, the host's document id, revision and
# partition its metadata names, its document hash, and its item type with the part of a
# thread it holds and, on a thread's first part, how many parts there are
# (`_THREAD_KEYS`), and whether a mail upload wrote it (`MAIL_UPLOAD_KEY`).
_STORED_COLUMNS = (
    "source_uri, "
    "JSONExtractString(metadata, 'source_document_id') AS document_id, "
    "JSONExtractString(metadata, 'source_revision') AS source_revision, "
    f"{_PARTITION} AS source_partition, "
    "content_sha256, "
    "JSONExtractString(access_json, 'checked_at') AS access_checked_at, "
    "JSONExtractString(metadata, {item_type_key:String}) AS item_type, "
    "JSONExtractUInt(metadata, {part_key:String}) AS part, "
    "JSONExtractUInt(metadata, {parts_key:String}) AS parts, "
    "JSONExtractString(metadata, {upload_key:String}) != '' AS uploaded"
)


def _stored_copy(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "source_uri": str(row["source_uri"]),
        "document_id": str(row.get("document_id") or ""),
        "source_revision": str(row.get("source_revision") or ""),
        "source_partition": str(row.get("source_partition") or ""),
        "content_sha256": hash_text(row.get("content_sha256")),
        "searchable": bool(row.get("searchable")),
        "access_checked_at": str(row.get("access_checked_at") or ""),
        "item_type": str(row.get("item_type") or ""),
        "part": int(row.get("part") or 0),
        "parts": int(row.get("parts") or 0),
        "uploaded": bool(row.get("uploaded")),
    }


async def assigned_stored(
    org: str,
    namespace: str,
    source_id: str,
    after: str,
    limit: int,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """One page of what the assigned source `source_id` holds (`assigned_copies`), in
    address order past `after`: each live copy's address, the host's document id and
    revision its metadata names, its document hash, and whether its chunks are live
    (`searchable`): a write cut between its document row and its chunks leaves a copy
    nobody can search. No document text is read.

    Two statements: the page's addresses, then the copies, with the chunks read up to
    the page's last address, so a page reads its own chunks and not the rest of the
    source's. When a copy of the page is retired between the two, the copy that takes
    its place lies past that address and reads as not searchable: its next upload is
    answered `unchanged`."""
    client = ch or _default_client()
    uris = await assigned_copies(org, namespace, source_id, after, limit, ch=client)
    if not uris:
        return []
    has_live_chunks = has_live_chunks_sql(
        "org = {org:String} AND namespace = {ns:String} "
        "AND startsWith(source_uri, {prefix:String}) "
        "AND source_uri > {after:String} AND source_uri <= {last:String}",
        _LIVE_SQL,
    )
    rows = await client.query_all(
        f"SELECT {_STORED_COLUMNS}, {has_live_chunks} AS searchable "
        f"{_ASSIGNED_COPIES} AND source_uri > {{after:String}} "
        "ORDER BY source_uri LIMIT {limit:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "prefix": assigned_prefix(source_id),
            "actor": SYNC_WORKER_ACTOR,
            "after": after,
            "last": uris[-1],
            "limit": limit,
            **_THREAD_KEYS,
        },
    )
    return [_stored_copy(r) for r in rows]


async def assigned_stored_at(
    org: str, namespace: str, source_id: str, uris: list[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """What the assigned source `source_id` holds at `uris`, as `assigned_stored` answers
    a copy, in address order: an address with no live copy of the source is left out.

    One statement. In `loom.documents` each address is a point of the sort key inside
    `(org, namespace)`, so the documents read follow the addresses asked for.
    `loom.chunks` sorts by embedding model before address, in granules of up to 8,192
    rows, so each address selects the whole granules its chunks lie in: the source's
    whole chunk range once the addresses reach every granule of it."""
    wanted = sorted(set(uris))
    if not wanted:
        return []
    has_live_chunks = has_live_chunks_sql(
        "org = {org:String} AND namespace = {ns:String} AND source_uri IN {uris:Array(String)}",
        _LIVE_SQL,
    )
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_STORED_COLUMNS}, {has_live_chunks} AS searchable "
        f"{_ASSIGNED_COPIES} AND source_uri IN {{uris:Array(String)}} "
        "ORDER BY source_uri LIMIT {limit:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "prefix": assigned_prefix(source_id),
            "actor": SYNC_WORKER_ACTOR,
            "uris": wanted,
            "limit": len(wanted),
            **_THREAD_KEYS,
        },
    )
    return [_stored_copy(r) for r in rows]


async def document_at(
    org: str, namespace: str, uri: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The live document at `uri`, whoever wrote it: its actor, its title, the revision
    and partition its metadata names, the digest of the bytes it was read from
    (`BYTES_KEY`, '' for none), when it was derived (`DERIVED_AT_KEY`, '' for none), its
    document hash, whether its chunks are live, its access list and its quoted sections
    (`unfurl_json`, which the unchanged check binds to the hash, so no text is read); None
    when no live document is there."""
    has_live_chunks = has_live_chunks_sql(
        "org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}",
        _LIVE_SQL,
    )
    row = await (ch or _default_client()).query_one(
        f"SELECT {_held_columns(has_live_chunks)} FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String} "
        "AND superseded_at IS NULL LIMIT 1",
        params={
            "org": org,
            "ns": namespace,
            "uri": uri,
            "bytes_key": BYTES_KEY,
            "derived_key": DERIVED_AT_KEY,
        },
    )
    return None if row is None else _held_of(row)


async def documents_at(
    org: str, namespace: str, uris: Collection[str], *, ch: _CHClient | None = None
) -> dict[str, dict[str, Any]]:
    """`document_at` for each of `uris` in one statement, by address: an address with no
    live document is left out. The addresses travel as the external table `listed`, as
    `revisions_at` sends them, and the live chunks read are those of the listed addresses
    alone. A decision statement: its answers decide which uploads are written."""
    wanted = sorted(set(uris))
    if not wanted:
        return {}
    listed = ExternalData(
        file_name="listed",
        data="\n".join(json.dumps({"source_uri": u}) for u in wanted).encode(),
        fmt="JSONEachRow",
        structure=["source_uri String"],
    )
    scope = f"org = {{org:String}} AND namespace = {{ns:String}} AND {_LISTED}"
    has_live_chunks = has_live_chunks_sql(scope, live_chunk_sql(namespace="ns", addresses=_LISTED))
    with decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT source_uri, {_held_columns(has_live_chunks)} "
            f"FROM loom.documents FINAL WHERE {scope} AND superseded_at IS NULL "
            "LIMIT 1 BY source_uri LIMIT {n:UInt32}",
            params={
                "org": org,
                "ns": namespace,
                "n": len(wanted),
                "bytes_key": BYTES_KEY,
                "derived_key": DERIVED_AT_KEY,
            },
            external_data=listed,
        )
    return {str(row["source_uri"]): _held_of(row) for row in rows}


def _held_columns(has_live_chunks: str) -> str:
    """The columns `_held_of` reads, whether the chunks are live from `has_live_chunks`;
    the statement binds `bytes_key` to `BYTES_KEY` and `derived_key` to `DERIVED_AT_KEY`."""
    return (
        "actor, title, "
        "JSONExtractString(metadata, 'source_revision') AS source_revision, "
        f"{_PARTITION} AS source_partition, "
        "JSONExtractString(metadata, {bytes_key:String}) AS bytes_sha256, "
        "JSONExtractString(metadata, {derived_key:String}) AS derived_at, "
        f"content_sha256, {has_live_chunks} AS searchable, access_json, unfurl_json"
    )


def _held_of(row: Mapping[str, Any]) -> dict[str, Any]:
    """A live document as `document_at` and `documents_at` answer it."""
    return {
        "actor": str(row.get("actor") or ""),
        "title": str(row.get("title") or ""),
        "source_revision": str(row.get("source_revision") or ""),
        "bytes_sha256": str(row.get("bytes_sha256") or ""),
        "source_partition": str(row.get("source_partition") or ""),
        "content_sha256": hash_text(row.get("content_sha256")),
        "searchable": bool(row.get("searchable")),
        "access": access_list.from_json(str(row.get("access_json") or "")),
        "unfurl_json": str(row.get("unfurl_json") or ""),
        # When a rolling copy was derived ('' for none), from which its window counts.
        "derived_at": str(row.get("derived_at") or ""),
    }


async def assigned_held(
    org: str, namespace: str, source_id: str, uris: list[str], *, ch: _CHClient | None = None
) -> list[str]:
    """Which of `uris` are live copies the assigned source `source_id` owns
    (`assigned_copies`), in address order."""
    if not uris:
        return []
    rows = await (ch or _default_client()).query_all(
        f"SELECT source_uri {_ASSIGNED_COPIES} AND source_uri IN {{uris:Array(String)}} "
        "ORDER BY source_uri LIMIT {limit:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "prefix": assigned_prefix(source_id),
            "actor": SYNC_WORKER_ACTOR,
            "uris": sorted(set(uris)),
            "limit": len(set(uris)),
        },
    )
    return [str(r["source_uri"]) for r in rows]


async def mailbox_access(
    org: str, namespace: str, source_id: str, mailbox: str, *, ch: _CHClient | None = None
) -> str | None:
    """The `access_json` of the newest live email thread copy the assigned source
    `source_id` owns at `namespace` (`assigned_copies`) read from `mailbox`; None when it
    holds none. One row: the list is compared in Python, never hashed here. A decision
    read: its answer decides whether an upload is written."""
    with decision_reads():
        row = await (ch or _default_client()).query_one(
            f"SELECT access_json {_ASSIGNED_COPIES} "
            "AND JSONExtractString(metadata, {item_type_key:String}) = {thread:String} "
            "AND JSONExtractString(metadata, {mailbox_key:String}) = {mailbox:String} "
            "ORDER BY ingested_at DESC, version DESC LIMIT 1",
            params={
                "org": org,
                "ns": namespace,
                "prefix": assigned_prefix(source_id),
                "actor": SYNC_WORKER_ACTOR,
                "item_type_key": ITEM_TYPE_KEY,
                "thread": email_thread.FORMAT,
                "mailbox_key": email_thread.MAILBOX_KEY,
                "mailbox": mailbox,
            },
        )
    return None if row is None else str(row.get("access_json") or "")


async def count_mailbox_threads(
    org: str, namespace: str, source_id: str, *, ch: _CHClient | None = None
) -> dict[str, int]:
    """{mailbox: how many email threads from it the assigned source `source_id` holds at
    `namespace`} (`assigned_copies`), each thread counted once by its first part, by the
    mailbox that part names: '' for the threads whose first part names none. A mailbox
    with none is absent. One statement over the source's key range."""
    rows = await (ch or _default_client()).query_all(
        "SELECT JSONExtractString(metadata, {mailbox_key:String}) AS mailbox, count() AS n "
        f"{_ASSIGNED_COPIES} "
        "AND JSONExtractString(metadata, {item_type_key:String}) = {thread:String} "
        f"AND NOT {_LATER_PART} GROUP BY mailbox",
        params={
            "org": org,
            "ns": namespace,
            "prefix": assigned_prefix(source_id),
            "actor": SYNC_WORKER_ACTOR,
            "mailbox_key": email_thread.MAILBOX_KEY,
            **_THREAD_KEYS,
            "thread": email_thread.FORMAT,
        },
    )
    return {str(r["mailbox"]): int(r["n"]) for r in rows}


# A copy's list as `access_list.to_json` stores one with no time it was read: the keys are
# sorted, so `checked_at` is always followed by another key.
_LIST_ENTRIES = 'replaceRegexpOne(access_json, \'"checked_at":"[^"]*",\', \'\')'


async def uploaded_threads(
    org: str,
    namespace: str,
    source_id: str,
    mailbox_sha256: str,
    entries_json: str,
    due_ms: int,
    limit: int,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The live copies of the assigned source `source_id` at `namespace`
    (`assigned_copies`) that a mail upload wrote for the mailbox whose hash is
    `mailbox_sha256` (`MAIL_UPLOAD_KEY`): each one's address, when its list was read, and
    whether it is to be renewed (`stale`): its list, less that time, is not `entries_json`,
    or was read before `due_ms` (epoch milliseconds, a list with no time read at 0); with
    the title, tags and metadata its renewal writes again only for a stale one (empty for
    the others). At most `limit`, those off the entries first, then the oldest, then in
    address order, so each page renews the copies the one before left. One statement: no
    row says no such copy is left, and a row not stale says every stale one was read, the
    first such the oldest. A decision read, after the turn's own writes of the mailbox's
    threads: its answer decides which copies take the mailbox's list."""
    with sequential_reads(), decision_reads():
        # Aliased apart from the columns, which the filter reads.
        rows = await (ch or _default_client()).query_all(
            f"SELECT source_uri, {_LIST_ENTRIES} != {{entries:String}} AS moved, "
            f"{_LIST_CHECKED_MS} AS checked_ms, "
            "JSONExtractString(access_json, 'checked_at') AS list_checked_at, "
            "moved OR checked_ms < {due_ms:Int64} AS stale, "
            "if(stale, title, '') AS stale_title, "
            "if(stale, tags, emptyArrayString()) AS stale_tags, "
            f"if(stale, metadata, '') AS stale_metadata {_ASSIGNED_COPIES} "
            "AND JSONExtractString(metadata, {upload_key:String}) = {mailbox:String} "
            "ORDER BY moved DESC, stale DESC, checked_ms, source_uri LIMIT {limit:UInt32}",
            params={
                "org": org,
                "ns": namespace,
                "prefix": assigned_prefix(source_id),
                "actor": SYNC_WORKER_ACTOR,
                "upload_key": MAIL_UPLOAD_KEY,
                "mailbox": mailbox_sha256,
                "entries": entries_json,
                "due_ms": due_ms,
                "limit": limit,
            },
        )
    return [
        {
            "source_uri": str(r["source_uri"]),
            "checked_at": str(r["list_checked_at"] or ""),
            "title": str(r["stale_title"]),
            "tags": [str(t) for t in r["stale_tags"]],
            "metadata": json_object(str(r["stale_metadata"] or "")),
            "stale": bool(r["stale"]),
        }
        for r in rows
    ]


async def _copies_served(
    org: str, namespace: str, labels: label_scope.LabelScope | None
) -> label_scope.LabelScope | None:
    """The scope a count of assigned copies in `namespace` keeps them by: `labels`, the
    caller's scope of `namespace`, over its own rows, since a copy is stored in its home
    alone, never in a derived shadow; None for a count with no scope, which decides what
    happens to every copy (a retirement, a turn's room) and counts each one. A copy of a
    namespace source can carry a removal entry, so a caller's count leaves out those its
    scope hides (`label_scope.removals_and`), as every other read of the copies answers
    them missing. Either count reads the source's key range whole and leaves copies out
    after the read, and the granule at the range's edge can hold rows of the names
    sorted beside it once parts merge, so the request's store figures are held back
    first: by the scope where it leaves rows out, else where the org may hold a labelled
    row (`request_work.withhold_store_parts_under`, `withhold_store_parts_in`)."""
    if labels is None:
        await request_work.withhold_store_parts_in(org)
        return None
    if labels.targets != (namespace,):
        raise ValueError("a copy count takes a label scope over its namespace alone")
    own = label_scope.without_shadows(labels)
    await request_work.withhold_store_parts_under(org, own)
    return own


async def count_assigned_copies(
    org: str,
    namespace: str,
    source_id: str,
    *,
    besides: str = "",
    labels: label_scope.LabelScope | None = None,
    ch: _CHClient | None = None,
) -> int:
    """How many live copies the assigned source `source_id` owns (`assigned_copies`), the
    one at the address `besides` left out ('' leaves none out): every one, or with
    `labels`, the caller's scope of `namespace`, those it serves (`_copies_served`)."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "prefix": assigned_prefix(source_id),
        "actor": SYNC_WORKER_ACTOR,
        "besides": besides,
    }
    own = await _copies_served(org, namespace, labels)
    served = label_scope.removals_and(own, namespace, params) if own else ""
    row = await (ch or _default_client()).query_one(
        f"SELECT count() AS n {_ASSIGNED_COPIES}{served} AND source_uri != {{besides:String}}",
        params=params,
    )
    return int((row or {}).get("n") or 0)


# A copy that holds a later part of an email thread (`_THREAD_KEYS`).
_LATER_PART = (
    "(JSONExtractString(metadata, {item_type_key:String}) = {thread:String} "
    "AND JSONExtractUInt(metadata, {part_key:String}) > 0)"
)


async def count_assigned_documents_by_partition(
    org: str,
    namespace: str,
    source_id: str,
    *,
    besides: str,
    limit: int,
    ch: _CHClient | None = None,
) -> tuple[int, dict[str, int]]:
    """How many documents the assigned source `source_id` holds, the copy at the address
    `besides` left out ('' leaves none out): its live copies (`assigned_copies`) less the
    later parts of its email threads, so a thread counts once, as a listing names it. And
    how many of them each partition holds: the `limit` largest partitions, the documents
    of no partition under ''. One statement over the source's key range: the total is
    summed over every partition before the limit. A decision statement: the counts
    decide which absent copies a turn retires."""
    with decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT {_PARTITION} AS partition, count() AS n, sum(count()) OVER () AS total "
            f"{_ASSIGNED_COPIES} AND source_uri != {{besides:String}} AND NOT {_LATER_PART} "
            "GROUP BY partition ORDER BY n DESC, partition LIMIT {limit:UInt32}",
            params={
                "org": org,
                "ns": namespace,
                "prefix": assigned_prefix(source_id),
                "actor": SYNC_WORKER_ACTOR,
                "besides": besides,
                **_THREAD_KEYS,
                "thread": email_thread.FORMAT,
                "limit": limit,
            },
        )
    total = int(rows[0]["total"]) if rows else 0
    return total, {str(r["partition"]): int(r["n"]) for r in rows}


async def assigned_partitions(
    org: str, namespace: str, source_id: str, uris: list[str], *, ch: _CHClient | None = None
) -> dict[str, str]:
    """The partition of each live copy among `uris` that the assigned source `source_id`
    owns (`assigned_held`), by address; '' for a copy of no partition. A decision
    statement: the partition decides whether a copy reported absent is retired."""
    wanted = sorted(set(uris))
    if not wanted:
        return {}
    with decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT source_uri, {_PARTITION} AS partition {_ASSIGNED_COPIES} "
            "AND source_uri IN {uris:Array(String)} LIMIT {limit:UInt32}",
            params={
                "org": org,
                "ns": namespace,
                "prefix": assigned_prefix(source_id),
                "actor": SYNC_WORKER_ACTOR,
                "uris": wanted,
                "limit": len(wanted),
            },
        )
    return {str(r["source_uri"]): str(r["partition"]) for r in rows}


# The sources one count statement names. Each is a bound parameter, which travels as a
# form field, and ClickHouse refuses a request of more than `http_max_fields` fields,
# 1,000 by default: half of that, for a server configured lower.
_COUNT_SOURCES = 500  # not a setting: follows ClickHouse's default limit of form fields


async def _count_by_source(
    org: str,
    namespace: str,
    source_ids: list[str],
    aggregate: str,
    bind: Callable[[list[str]], Mapping[str, Any]],
    ch: _CHClient | None,
    labels: label_scope.LabelScope | None = None,
) -> dict[str, int]:
    """`aggregate`, an expression over one source's live copies (`assigned_copies`) that
    may read `copy_source`, for each assigned source of `source_ids` that owns a copy, by
    the source id each copy address names: over every copy, or with `labels`, the
    caller's scope of `namespace`, those it serves (`_copies_served`). `bind(ids)`
    answers the parameters `aggregate` reads for one statement's ids.

    Each asked source is held by its own start of the sort key, so the statement reads
    the granules the asked sources' key ranges lie in, not the rest of the namespace's
    copies; a comparison of the id inside the address would give no key range and read
    every copy of the namespace.
    Its planning grows with the sources asked, not with the copies the namespace holds.
    One statement for up to `_COUNT_SOURCES` sources, and one more for each further
    such list; none, and no hold, for no source."""
    if not source_ids:
        return {}
    own = await _copies_served(org, namespace, labels)
    client = ch or _default_client()
    counts: dict[str, int] = {}
    for at in range(0, len(source_ids), _COUNT_SOURCES):
        some = source_ids[at : at + _COUNT_SOURCES]
        ranges = [assigned_prefix(source_id) for source_id in some]
        params: dict[str, Any] = {
            "org": org,
            "ns": namespace,
            # The longest start, character by character, that the asked addresses share.
            "prefix": os.path.commonprefix(ranges),
            "actor": SYNC_WORKER_ACTOR,
            "limit": len(ranges),
            **bind(some),
        }
        params.update({f"range{n}": start for n, start in enumerate(ranges)})
        asked = " OR ".join(
            f"startsWith(source_uri, {{range{n}:String}})" for n in range(len(ranges))
        )
        served = label_scope.removals_and(own, namespace, params) if own else ""
        rows = await client.query_all(
            f"SELECT {copy_source_sql(params)} AS copy_source, {aggregate} AS n "
            f"{_ASSIGNED_COPIES}{served} AND ({asked}) GROUP BY copy_source "
            "LIMIT {limit:UInt32}",
            params=params,
        )
        counts.update({str(r["copy_source"]): int(r["n"]) for r in rows})
    return counts


async def count_copies_by_source(
    org: str,
    namespace: str,
    source_ids: Sequence[str],
    *,
    labels: label_scope.LabelScope | None = None,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """How many live copies each assigned source of `source_ids` owns
    (`assigned_copies`), by source id, each held to its key range (`_count_by_source`):
    every one, or with `labels`, the caller's scope of `namespace`, those it serves. A
    source that owns none is absent."""
    return await _count_by_source(
        org, namespace, sorted(set(source_ids)), "count()", lambda _ids: {}, ch, labels
    )


# A copy's time its access list was read, in epoch milliseconds; 0 for none, or for one
# that does not parse, which the read plan judges no evidence either.
_LIST_CHECKED_MS = (
    "ifNull(toUnixTimestamp64Milli(parseDateTime64BestEffortOrNull("
    "JSONExtractString(access_json, 'checked_at'), 3, 'UTC')), 0)"
)


async def count_stale_lists(
    org: str, mirror: str, cutoffs: Mapping[str, datetime], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """For each assigned source id in `cutoffs` that owns a copy in `mirror`, its live
    copies whose access list was read before the source's cutoff, holds no time it was
    read, or one that does not parse, each source held to its key range
    (`_count_by_source`). A source that owns no copy is absent."""

    def bind(ids: list[str]) -> dict[str, Any]:
        # Parallel arrays: each id's cutoff, in epoch milliseconds.
        cuts = [int(as_aware_utc(cutoffs[source_id]).timestamp() * 1000) for source_id in ids]
        return {"ids": ids, "cuts": cuts}

    stale = (
        f"countIf({_LIST_CHECKED_MS} < "
        "{cuts:Array(Int64)}[indexOf({ids:Array(String)}, copy_source)])"
    )
    return await _count_by_source(org, mirror, sorted(cutoffs), stale, bind, ch)


__all__ = [
    "ASSIGNED_PAGE_SIZE",
    "AssignedRow",
    "DOCUMENTS_LIMIT",
    "DirectoryRow",
    "GapSource",
    "NamedCopy",
    "PAGE_START",
    "REVISIONS_PAGE",
    "STATES_PAGE",
    "SUBJECT_SOURCES_MAX",
    "SubjectSource",
    "TABLE",
    "active_count",
    "active_sources_of",
    "addresses_in",
    "admission_holders",
    "all_active_sources",
    "assigned_across",
    "assigned_copies",
    "assigned_held",
    "assigned_sources_page",
    "assigned_stored",
    "assigned_stored_at",
    "container_counts",
    "copies_at",
    "copy_titles",
    "count_assigned_copies",
    "count_assigned_documents_by_partition",
    "count_stale_lists",
    "count_copies_by_source",
    "count_documents",
    "count_items",
    "count_mailbox_threads",
    "directory_row",
    "document_at",
    "every_copy",
    "get_source",
    "holds_assigned",
    "inactive_namespaces",
    "insert_assigned_source",
    "insert_source",
    "insert_worker_registration",
    "is_agent_home",
    "latest_by_id",
    "latest_source",
    "lent_by",
    "list_sources",
    "mailbox_access",
    "member_entry",
    "page_addresses",
    "pending_delete_sources",
    "read_backfill_state",
    "read_states",
    "read_states_across",
    "read_states_by_id",
    "read_states_of",
    "revalidation_page",
    "revisions_at",
    "source_documents",
    "source_revisions",
    "sources_changed_since",
    "sources_in",
    "sources_with_gap_above",
    "spliced",
    "state_row",
    "summaries_moved",
    "summary_orphans",
    "sync_copies",
    "trust_made",
    "upload_addresses",
    "uploaded_threads",
    "worker_history_owners",
    "write_backfill_state",
    "write_erased",
    "write_state",
    "written_by_others",
]

# A higher limit clears it; a listing cut short would keep or remove the wrong rows.
_WORKER_RESTORE_BOUND = (
    "more source worker accounts or registrations than "
    "LOOM_KNOWLEDGE_CONNECTED_REGISTRY_SCAN_LIMIT reads"
)


async def worker_restore_inventory(*, ch: _CHClient | None = None) -> list[tuple[str, str, int]]:
    """Each `(org, connection_id)` the worker-marked rows other than assignments name
    (`WORKER_RESTORE_ROWS`), with the number of its raw rows no worker account can vouch
    for (`WORKER_UNVERIFIABLE`). Read without FINAL and with sequential consistency, so
    a version a merge has not replaced and a row another replica wrote count; a larger
    set than the registry scan bound refuses rather than truncates. In Postgres mode the
    frozen ClickHouse rows count with the Postgres ones (the module docstring)."""
    maximum = settings.knowledge_connected_registry_scan_limit
    rows = await _worker_restore_inventory(maximum, ch)
    held = await pg_sources.worker_restore_inventory(limit=maximum + 1) if pg.enabled() else []
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for row in [*rows, *held]:
        counts[str(row["org"]), str(row["connection_id"])] += int(row["unreadable"])
    found = [(org, connection, n) for (org, connection), n in sorted(counts.items())]
    if len(found) > maximum:
        raise RestoreRefused(_WORKER_RESTORE_BOUND)
    return found


async def _worker_restore_inventory(maximum: int, ch: _CHClient | None) -> list[dict[str, Any]]:
    with sequential_reads():
        return await (ch or _default_client()).query_all(
            f"SELECT org, connection_id, countIf({WORKER_UNVERIFIABLE}) AS unreadable "
            f"FROM {TABLE} WHERE {WORKER_RESTORE_ROWS} "
            "GROUP BY org, connection_id ORDER BY org, connection_id LIMIT {limit:UInt64}",
            params={"limit": maximum + 1},
        )


async def worker_account_sources(
    org: str, connections: Sequence[str], *, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """Each distinct registration, by namespace, name and id, among the org's raw worker
    rows bound to `connections` (`WORKER_ACCOUNT_ROWS`): what a restore removes, and what
    retirement needs to find its copies. Past the registry scan bound it refuses. In
    Postgres mode it lists the Postgres rows' registrations, then those of the frozen
    ClickHouse rows (the module docstring)."""
    maximum = settings.knowledge_connected_registry_scan_limit
    found: dict[tuple[str, str, str], KnowledgeSource] = {}
    if pg.enabled():
        keys = await pg_sources.worker_account_sources(org, connections, limit=maximum + 1)
        if len(keys) > maximum:
            raise RestoreRefused(_WORKER_RESTORE_BOUND)
        found = {key: _account_source(org, *key) for key in keys}
    with sequential_reads():
        for part in ch_params.chunks(list(connections)):
            rows = await (ch or _default_client()).query_all(
                "SELECT namespace, name, toString(source_id) AS source_id "
                f"FROM {TABLE} WHERE {WORKER_ACCOUNT_ROWS} "
                "GROUP BY namespace, name, source_id ORDER BY namespace, name, source_id "
                "LIMIT {limit:UInt64}",
                params={"org": org, "connections": part, "limit": maximum + 1},
            )
            if len(rows) > maximum:
                raise RestoreRefused(_WORKER_RESTORE_BOUND)
            for row in rows:
                # A registration whose versions name two accounts answers in two lists.
                namespace, name, source_id = (
                    str(row["namespace"]),
                    str(row["name"]),
                    str(row["source_id"]),
                )
                found[namespace, name, source_id] = _account_source(org, namespace, name, source_id)
    return list(found.values())


def _account_source(org: str, namespace: str, name: str, source_id: str) -> KnowledgeSource:
    return KnowledgeSource(
        org=org,
        namespace=namespace,
        name=name,
        kind="mcp",
        source_id=source_id,
        access=MIRRORED_ACCESS,
        credential_mode="worker",
        active=False,
    )


async def erase_worker_accounts(
    org: str, namespace: str, connections: Sequence[str], *, ch: _CHClient | None = None
) -> None:
    """Delete every raw version, active or not, of the namespace's worker rows bound to
    `connections` (`WORKER_ACCOUNT_ROWS`). The caller holds this namespace's source
    lease. In Postgres mode the Postgres rows go first, then main's delete of the
    ClickHouse rows the first boot copied."""
    if pg.enabled():
        await pg_sources.erase_worker_accounts(org, namespace, connections)
    for part in ch_params.chunks(list(connections)):
        await mutate_org(
            [org],
            f"DELETE FROM {TABLE} WHERE namespace = {{ns:String}} AND {WORKER_ACCOUNT_ROWS}",
            params={"org": org, "ns": namespace, "connections": part},
            settings={"lightweight_deletes_sync": 2},
            client=ch or _default_client(),
        )


async def worker_history_owners(
    *, org: str | None = None, ch: _CHClient | None = None
) -> list[tuple[str, str]]:
    """Every (org, owner_subject) that owns a worker-marked row in any namespace, read
    without FINAL, so an older version a merge has not yet replaced counts too; a larger
    set than the registry scan bound refuses rather than truncates. In Postgres mode the
    owners of the frozen ClickHouse rows are listed too (the module docstring)."""
    maximum = settings.knowledge_connected_registry_scan_limit
    where = WORKER_HISTORY
    params: dict[str, Any] = {"limit": maximum + 1}
    if org is not None:
        where += " AND org = {org:String}"
        params["org"] = org
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT DISTINCT org, owner_subject FROM {TABLE} WHERE {where} "
            "AND owner_subject != '' ORDER BY org, owner_subject LIMIT {limit:UInt64}",
            params=params,
        )
    owners = [(str(row["org"]), str(row["owner_subject"])) for row in rows]
    if pg.enabled():
        held = await pg_sources.worker_history_owners(org=org, limit=maximum + 1)
        owners = sorted({*owners, *held})
    if len(owners) > maximum:
        raise RuntimeError("worker_source_owner_bound")
    return owners


# The key connected_history merges the two stores' rows on, in the order both sort them.
_HISTORY_ORDER = (
    "org",
    "owner_subject",
    "source_kind",
    "namespace",
    "name",
    "source_id",
    "connection_id",
)


async def connected_history(
    *, owner: tuple[str, str, str] | None = None, ch: _CHClient | None = None
) -> list[KnowledgeSource]:
    """Metadata of every historical native connected source id, including replaced
    names; worker-marked rows are left out. In Postgres mode the frozen ClickHouse rows'
    source ids are listed too (the module docstring)."""
    maximum = settings.knowledge_connected_registry_scan_limit
    rows = await _connected_history(owner, maximum, ch)
    if pg.enabled():
        held = await pg_sources.connected_history(owner=owner or None, limit=maximum + 1)
        both = {tuple(str(row[c]) for c in _HISTORY_ORDER): row for row in [*held, *rows]}
        rows = [both[key] for key in sorted(both)]
    if len(rows) > maximum:
        raise RestoreRefused("connected_restore_inventory_bound")
    return [
        KnowledgeSource(
            org=row["org"],
            namespace=row["namespace"],
            name=row["name"],
            kind=row["source_kind"],
            source_id=str(row["source_id"]),
            owner_subject=row["owner_subject"],
            connection_id=row["connection_id"],
            credential_mode="connected",
            access="mirrored",
        )
        for row in rows
    ]


async def _connected_history(
    owner: tuple[str, str, str] | None, maximum: int, ch: _CHClient | None
) -> list[dict[str, Any]]:
    where = f"credential_mode = 'connected' AND NOT {WORKER_HISTORY}"
    if owner:
        where += " AND (org, owner_subject, source_kind) = {owner:Tuple(String, String, String)}"
    return await (ch or _default_client()).query_all(
        "SELECT DISTINCT org, namespace, name, source_id, source_kind, owner_subject, "
        f"connection_id FROM {TABLE} WHERE {where} "
        "ORDER BY org, owner_subject, source_kind, namespace, name, source_id, connection_id "
        "LIMIT {limit:UInt64}",
        params={"owner": owner or ("", "", ""), "limit": maximum + 1},
    )
