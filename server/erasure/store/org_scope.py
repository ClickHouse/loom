"""What an org's deletion does to each table (docs/architecture/cells.md, "Deleting an
org"), and the statements of the org_delete job that reach them.

ClickHouse. Every table with an `org` column is class `org` unless it is listed below: its
rows go in the job's coalesced delete, one statement a table naming every org due
(`delete_orgs`), or one partition drop an org from a replicated `NAMESPACES` partitioned by
org, and its count reads it (`count_orgs`). A table of `ORG_KEPT` keeps the org's rows, and
one of `ORG_STEP` is reached by an erasure step the job calls once per org, and one of
`ORG_DERIVED` is rebuilt from tables the delete takes. Each table with no `org` column is in
`ORG_LESS` with its class (`expiry`, `deployment` or `dropped`) and its reason, or in
`ORG_STEP`. `BATCH_LOGS`, in `ORG_STEP`, goes beside the coalesced delete and count, by the
content ids the orgs' deletions recorded (`delete_batch_logs`, `count_batch_logs`): a row
written before the cell's upgrade to this build carries `org` ''.
tests/unit/test_org_deletion.py holds the lists to schemas/schema.sql.

Postgres. Each table with an `org` column is in `PG_ORG_BATCHES`, deleted in transactions
of at most `org_delete_batch_rows` rows walked in primary-key order (`delete_pg_batch`);
in `CONTENT_KEY_TABLES`, which the content key step deletes in one transaction
(`delete_content_keys`); in `PG_ORG_CONTENT`, the content directory, which the content
shard step deletes; in `PG_ORG_KEPT` with its reason; or is the audit outbox, which the
job publishes. The source worker accounts are revoked at their workers before the first
batch.

`loom.control_state`, in `ORG_STEP`, is reached through the control state's own backend, and
under Postgres through the ClickHouse one too, which keeps what was written before the
deployment moved (`delete_control_state`, `control_state_residue`).
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
from collections.abc import Mapping, Sequence
from typing import Any, Literal
from urllib.parse import quote

from server.core import (
    ch_names,
    content_directory,
    content_keys,
    control_state,
    object_store,
    pg,
    pg_code_repos,
    pg_mirrors,
    replicas,
    shard_replaced_tables,
)
from server.core.cell_ch import databases
from server.core.ch import decision_reads, sequential_reads
from server.core.ch_errors import error_line, retry_may_pass, timed_out
from server.core.ch_writes import read_acknowledged
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store import key_tables, mutations, org_deletions, removal_markers
from server.erasure.store.mutations import (
    LIGHTWEIGHT_PURGE_TABLES,
    run_keeper_delete,
    run_lightweight_delete,
    run_mutation,
)
from server.insights.domain.audit_chain import RECEIPT_TABLES
from server.memory.domain.lineage import MOVE_STAMP_PREFIX
from server.settings import settings

# The content writers' batch logs, keyed by the content directory's ids.
BATCH_LOGS = "loom.content_batch_logs"

# The org-keyed ClickHouse tables whose rows the deletion keeps, and why.
ORG_KEPT: dict[str, str] = {
    "loom.audit_log": "the audit trail outlives every erasure, an org's deletion included.",
    "loom.org_directory": (
        "with no router, the org's tombstone: its state and times, no display name or owner "
        "address, so its name is never used again."
    ),
    "loom.org_deletions": "with no router, the deletion's own record, kept with the tombstone.",
    "loom.erasure_requests": (
        "the record of the erasures asked of the deployment, which a restore runs again and "
        "the build before this one reads; aged out by its TTL."
    ),
    "loom.erasure_reversals": (
        "the record of erasures a restore ran again or took back; aged out with the requests."
    ),
    "loom.speaker_erasure_items": (
        "a speaker erasure's write-ahead lists, which a restore's replay of the kept requests "
        "reads; no content; aged out by its TTL."
    ),
    "loom.governance_outbox": (
        "the governance records of removals, the org's deletion among them, which a restore "
        "replays to take the rows out again; no content; no delete reaches the table."
    ),
}

# The tables an erasure step reaches, called once per org before the coalesced delete. The
# ledger is found through the rows naming the org, which go last.
ORG_STEP: dict[str, str] = {
    "loom.instance_transfer_orgs": "instance_transfers.drop",
    "loom.instance_transfers": "instance_transfers.drop",
    "loom.instance_transfer_parts": "instance_transfers.drop",
    # No erasure step of the census: keyed by the numeric org id the content key step
    # recorded on the deletion, it is listed last by `org_tables` under the Postgres
    # authority, and the job's delete (`delete_batch_logs`) and its count
    # (`count_batch_logs`) reach it by that id.
    BATCH_LOGS: "org_scope.delete_batch_logs",
    # No `org` column: each feature's keys name their subject. Those that name an org, the
    # decision moves' stamps, are deleted by prefix (`delete_control_state`) and counted
    # (`control_state_residue`); the other features' keys name no org.
    "loom.control_state": "org_scope.delete_control_state",
}

# The targets of a refreshable view that rebuilds them whole from tables the delete takes,
# so the org leaves them at the next refresh; a delete on one never finishes, as each refresh
# exchanges the table.
ORG_DERIVED: dict[str, str] = {
    "loom.code_term_df": "rebuilt every hour from loom.code_term_freq.",
}

OrgLessClass = Literal["expiry", "deployment", "dropped"]

# Every ClickHouse table with no `org` column (but `ORG_STEP`'s), with its class and why no
# deletion reaches it.
ORG_LESS: dict[str, tuple[OrgLessClass, str]] = {
    "loom.auth_attempts": ("expiry", "keyed hashes of sign-in attempts; 1-day TTL."),
    "loom.revoked_tokens": (
        "expiry",
        "token ids and subjects revoked, kept to their tokens' expiry; useless once the gate "
        "refuses the org.",
    ),
    "loom.oauth_signin_state": (
        "expiry",
        "sign-in state keyed by a digest, dropped past its credential's expiry.",
    ),
    "loom.memory_webhook_attempts": (
        "expiry",
        "per-event delivery attempts keyed by an event id; 3-day TTL.",
    ),
    "loom.usage_acted_credits": ("expiry", "hashes of credited write/read pairs; 3-day TTL."),
    "loom.analysis_secrets": ("deployment", "insights.query's sealed key and password."),
    "loom.knowledge_hold_key": ("deployment", "the key held document values are keyed under."),
    "loom.entity_hash_key": ("deployment", "the key entity records' match keys are keyed under."),
    "loom.assistant_service": ("deployment", "the assistant service's own configuration."),
    "loom.audit_checkpoints": (
        "deployment",
        "hash-chain checkpoints over the audit log and the read receipts.",
    ),
    "loom.audit_removal_markers": (
        "deployment",
        "the audit chain's removal markers: stream, record time and hash, reason, removal id.",
    ),
    "loom.authority_copy": ("deployment", "whether a pre-copy of the authority exists."),
    "loom.backup_points": ("deployment", "each native backup attempt of a table group."),
    "loom.blacklist_version": ("deployment", "the blacklist cache's version counter."),
    "loom.carry_acks": ("deployment", "each process's column-list fingerprints; 1-day TTL."),
    "loom.cell_heartbeats": ("deployment", "each process's heartbeat on a cell."),
    "loom.deployment_config": ("deployment", "the deployment's own configuration rows."),
    "loom.embedder_calibration": ("deployment", "the embedder's measured distribution."),
    "loom.frontend_assets": ("deployment", "the dashboard's built files."),
    "loom.instances": ("deployment", "one heartbeat row per process: build and host."),
    "loom.keyring_readers": ("deployment", "each process's keyring refresh; 1-day TTL."),
    "loom.knowledge_mirror_latch": ("deployment", "one deployment-wide enablement time."),
    "loom.provider_configuration": ("deployment", "the deployment's model providers."),
    "loom.retention_backfills": (
        "deployment",
        "how far the retention backfill got per table; an org name only as its resume point.",
    ),
    "loom.retention_tables": ("deployment", "each managed table's default retention and times."),
    "loom.runtime_overrides": ("deployment", "settings changed at run time."),
    "loom.scim_users": (
        "deployment",
        "SCIM users keyed by a uuid of the email, so no row says which org it belongs to.",
    ),
    "loom.signing_keys": ("deployment", "the deployment's token signing keys."),
    "loom.audit_keys": ("deployment", "the deployment's audit note signing keys."),
    "loom.storage_authority": ("deployment", "the deployment's memory authority and epoch."),
    "loom.deployment_moves": (
        "deployment",
        "the deployment moves and absorbs this store took part in.",
    ),
    "loom.move_partitions": (
        "deployment",
        "the partitions or whole tables a deployment move or an absorb copied here, and an "
        "absorb's claim and record of its orgs and its abandon mark.",
    ),
    "loom.worker_status": ("deployment", "each worker pass's outcome and counts."),
    "loom.namespace_write_keys": (
        "dropped",
        "namespace write keys, identifiers only; no longer used, and dropped later.",
    ),
}


@dataclasses.dataclass(frozen=True)
class Batch:
    """A Postgres table the deletion walks: its primary key's columns after `org`, each
    with its type, and whether its rows hold a publisher's lease (deliveries)."""

    table: str
    keys: tuple[tuple[str, str], ...]
    leased: bool = False


# In the order the job walks them: the deliveries first, each one's lease and audit row left
# behind (`delete_pg_batch`), before the journal rows that hold their audit rows.
PG_ORG_BATCHES: tuple[Batch, ...] = (
    Batch("loom.memory_deliveries", (("namespace", "text"), ("seq", "bigint")), leased=True),
    Batch("loom.memory_unconfirmed", (("namespace", "text"), ("id", "bigint"))),
    Batch(
        "loom.memory_current",
        tuple((c, "text") for c in ("namespace", "agent", "user_id", "session_id", "memory_key")),
    ),
    Batch("loom.memory_usage_counters", (("namespace", "text"), ("memory_id", "uuid"))),
    Batch(
        "loom.memory_journal",
        (("namespace", "text"), ("seq", "bigint"), ("committed_at", "timestamptz")),
    ),
    Batch("loom.memory_journal_floor", (("namespace", "text"),)),
    Batch(
        "loom.memory_vector_stage",
        (("namespace", "text"), ("memory_id", "uuid"), ("version", "bigint")),
    ),
    Batch("loom.memory_redactions", (("memory_id", "uuid"), ("version", "bigint"))),
    Batch(
        "loom.knowledge_deliveries",
        (("namespace", "text"), ("source_uri", "text"), ("version", "bigint")),
        leased=True,
    ),
    Batch("loom.knowledge_heads", (("namespace", "text"), ("source_uri", "text"))),
    Batch(
        "loom.knowledge_published",
        (
            ("namespace", "text"),
            ("source_uri", "text"),
            ("version", "bigint"),
            ("published_at", "timestamptz"),
        ),
    ),
    Batch("loom.knowledge_jobs", (("namespace", "text"), ("ingestion_id", "text"))),
    Batch("loom.knowledge_uploads", (("namespace", "text"), ("upload_id", "uuid"))),
    Batch(
        "loom.knowledge_schema_checks",
        tuple((c, "text") for c in ("namespace", "target_kind", "target_key", "agent")),
    ),
    Batch("loom.document_catalog", (("namespace", "text"), ("sha256", "text"))),
    Batch(
        "loom.document_uploaders",
        tuple((c, "text") for c in ("user_id", "namespace", "sha256", "location")),
    ),
    Batch("loom.knowledge_reports", (("namespace", "text"), ("report_id", "text"))),
    Batch("loom.corrections", (("namespace", "text"), ("correction_id", "text"))),
    Batch("loom.label_sets", (("namespace", "text"), ("label_set_id", "bigint"))),
    Batch(
        "loom.label_item_sets",
        (("item_set_id", "bigint"), ("mirror", "text"), ("source_uri", "text")),
    ),
    Batch(
        "loom.label_removals",
        (
            ("namespace", "text"),
            ("removed_namespace", "text"),
            ("incarnation", "bigint"),
            ("rule", "text"),
        ),
    ),
    Batch("loom.publication_requests", (("request_id", "text"),)),
    Batch(
        "loom.knowledge_datasets",
        (
            ("namespace", "text"),
            ("source_uri", "text"),
            ("doc_version", "bigint"),
            ("dataset_id", "text"),
        ),
    ),
    # Before the mirrored heads: a mirror send claimed before this batch raises the org's
    # quiet time by its lease left, so the ClickHouse delete comes after it can land.
    Batch("loom.mirror_deliveries", (("seq", "bigint"),), leased=True),
    Batch("loom.namespaces", (("namespace", "text"),)),
    Batch("loom.namespace_grants", (("namespace", "text"), ("subject", "text"))),
    # A group's member rows before the group.
    Batch("loom.principal_group_members", (("group_id", "text"), ("member", "text"))),
    Batch("loom.principal_groups", (("group_id", "text"),)),
    Batch("loom.collections", (("namespace", "text"),)),
    Batch("loom.mcp_worker_enrollment_challenges", (("nonce", "uuid"),)),
    # Only the accounts no worker can be asked about are left: the job deleted each other
    # one once its worker confirmed the token gone (`org_delete._revoked`).
    Batch("loom.mcp_worker_accounts", (("connection_id", "uuid"),)),
    Batch(
        "loom.mcp_worker_approvals",
        (("namespace", "text"), ("worker_id", "uuid"), ("profile_digest", "text")),
    ),
    Batch(
        "loom.mcp_worker_source_readers",
        (("namespace", "text"), ("source_id", "uuid"), ("subject", "text")),
    ),
    # No write of the org comes again: the gate refuses it and its name is retired.
    Batch(
        "loom.memory_refusals",
        (
            ("scope_kind", "text"),
            ("scope_value", "text"),
            ("user_id", "text"),
            ("kind", "text"),
            ("units", "integer"),
            ("digest", "text"),
        ),
    ),
    Batch("loom.idempotency", (("key_hash", "text"),)),
    Batch("loom.idempotency_fences", ()),
    # After the answers sealed under them, as the content keys' batch below.
    Batch("loom.answer_keys", (("day", "date"),)),
    # A job's part hash rows first, in batches of their own: an upload job may hold
    # hundreds, which the jobs batch would otherwise cascade in one transaction. No upload
    # records a part meanwhile: the gate refuses the org's writes.
    Batch("loom.job_part_hashes", (("job_id", "uuid"), ("seq", "integer"))),
    # A shipped index's header row, up to a few hundred KB: in batches of their own too.
    Batch("loom.job_headers", (("job_id", "uuid"),)),
    # A job's index rows go with it (ON DELETE CASCADE). A run in flight ends within the
    # stop wait: no claim takes a refused org's jobs.
    Batch("loom.jobs", (("id", "uuid"),)),
    Batch("loom.job_users", (("user_id", "text"), ("job_id", "uuid"))),
    Batch("loom.job_memories", (("namespace", "text"), ("memory_id", "uuid"), ("job_id", "uuid"))),
    Batch(
        "loom.learning_supporters",
        (
            ("namespace", "text"),
            ("candidate_id", "uuid"),
            ("user_id", "text"),
            ("session_id", "text"),
        ),
    ),
    Batch("loom.learning_candidates", (("namespace", "text"), ("candidate_id", "uuid"))),
    Batch("loom.org_admins", (("subject", "text"),)),
    Batch("loom.org_oidc_connections", (("connection_id", "uuid"),)),
    Batch("loom.org_token_issuers", (("issuer", "text"),)),
    # The org's tokens and bots: no token of a deleted org verifies, as its writes are refused.
    Batch("loom.service_accounts", (("name", "text"),)),
    Batch("loom.machine_identities", (("name", "text"),)),
    # The org's sessions' refresh grants: a deleted org's session refreshes nothing.
    Batch("loom.oauth_state", (("record_type", "text"), ("id", "text"))),
    # The org's invitations: no link of a deleted org admits anyone.
    Batch("loom.namespace_invites", (("namespace", "text"), ("invite_id", "text"))),
    # An org's SCIM tokens, then its SCIM users; the cell's users are under org '', which no
    # org deletion reaches.
    Batch("loom.org_scim_tokens", (("token_hash", "text"),)),
    Batch("loom.scim_users", (("id", "text"),)),
    # The org's single sign-on links: a deleted org's account signs in nobody.
    Batch("loom.sso_links", (("namespace", "text"), ("email", "text"))),
    # The org's people's email aliases: a deleted org's alias admits nobody.
    Batch("loom.person_aliases", (("person", "text"), ("address", "text"))),
    Batch("loom.graph_inflight", (("namespace", "text"), ("token", "uuid"))),
    Batch("loom.graph_writes", (("namespace", "text"),)),
    Batch("loom.org_scan_slots", (("slot", "integer"),)),
    Batch(
        "loom.upstream_budgets",
        (("credential_id", "text"), ("upstream", "text"), ("method_class", "text")),
    ),
    Batch("loom.budget_warning_claims", (("day", "date"), ("event_id", "uuid"))),
    Batch("loom.run_claims", (("namespace", "text"), ("run_id", "text"))),
    # The tasks before their counts: each delete of a task subtracts from its counter row.
    Batch("loom.tasks", (("task_id", "uuid"),)),
    # A task event a send pass holds, or the send that parked it, may still land: its
    # lease or its fence is waited out as a delivery's. A row never claimed has neither.
    Batch("loom.task_outbox", (("seq", "bigint"),), leased=True),
    Batch(
        "loom.task_counts",
        (
            ("inbox", "text"),
            ("namespace", "text"),
            ("status", "text"),
            ("blocked_on", "text"),
            ("shard", "smallint"),
        ),
    ),
    Batch(
        "loom.suite_revisions", (("namespace", "text"), ("suite", "text"), ("revision", "integer"))
    ),
    Batch(
        "loom.suite_result_sets",
        (
            ("namespace", "text"),
            ("memory_key", "text"),
            ("suite", "text"),
            ("recorded_at", "timestamptz"),
            ("id", "uuid"),
        ),
    ),
    Batch(
        "loom.suite_drafts",
        (
            ("namespace", "text"),
            ("suite", "text"),
            ("case_id", "text"),
            ("drafted_at", "timestamptz"),
            ("id", "uuid"),
        ),
    ),
    Batch("loom.suite_sends", (("namespace", "text"), ("token", "uuid"))),
    Batch("loom.cursors", (("consumer", "text"), ("namespace", "text"), ("scope", "text"))),
    Batch(
        "loom.cursor_entries",
        (
            ("consumer", "text"),
            ("namespace", "text"),
            ("scope", "text"),
            ("map", "text"),
            ("entry", "text"),
        ),
    ),
    Batch(
        "loom.summary_deliveries", (("namespace", "text"), ("user_id", "text"), ("token", "uuid"))
    ),
    Batch("loom.chunk_vector_state", (("namespace", "text"), ("slot", "text"))),
    Batch("loom.conversation_threads", (("namespace", "text"), ("thread_id", "text"))),
    Batch("loom.content_deliveries", (("namespace", "text"), ("token", "uuid"))),
    # A per-org content restore's runs: ids, steps and times, which no shard step reads.
    Batch("loom.content_restores", (("run_id", "uuid"),)),
    Batch(
        "loom.working_memory",
        tuple(
            (c, "text")
            for c in ("namespace", "agent", "user_id", "session_id", "run_id", "block_key")
        ),
    ),
    # Left behind, the recount would count the deleted org again each interval.
    Batch("loom.org_usage_counts", (("unit", "text"), ("shard", "smallint"))),
    # Appended, never inserted: a stopped deletion resumes at the index of its table.
    Batch(
        "loom.code_coverage_watches",
        (("namespace", "text"), ("commit_sha", "text"), ("inbox", "text")),
    ),
    Batch(
        "loom.conflict_allowlist",
        (("namespace", "text"), ("memory_key_a", "text"), ("memory_key_b", "text")),
    ),
    Batch("loom.namespace_calibration", (("namespace", "text"),)),
    Batch(
        "loom.conversation_states",
        (("namespace", "text"), ("thread_id", "text"), ("agent", "text"), ("msg_id", "text")),
    ),
    Batch("loom.conversation_marks", (("namespace", "text"),)),
    # A mirrored head, after `loom.mirror_deliveries` as the others.
    Batch("loom.code_repos", (("namespace", "text"),)),
    Batch("loom.shared_current", (("namespace", "text"), ("memory_key", "text"))),
    # Emptied by its heads' cascade above: its batch finds nothing.
    Batch(
        "loom.shared_sources",
        tuple((c, "text") for c in ("user_id", "namespace", "memory_key", "entry")),
    ),
    # After every table a row sealed under a content key lives in (`boot.sealed_tables`): a
    # deletion cancelled before this batch leaves no sealed row without its key. The content
    # shards' source and hold keys went at the content key step (`CONTENT_KEY_TABLES`).
    Batch("loom.content_keys", (("namespace", "text"), ("key_id", "uuid"))),
    Batch("loom.content_speaker_keys", ()),
    # Then the retirement row, and with it the org's wraps (ON DELETE CASCADE), every key
    # under them gone: a claim racing the deletion either took the row first, and the
    # cascade deletes the generation it made, or finds none and makes none.
    Batch("loom.content_key_retirements", ()),
    # Emptied by the retirement row's cascade above: its batch finds nothing.
    Batch("loom.content_key_wraps", (("generation", "integer"),)),
    # The document-source registry, its retirement queue and exclusion lists, with no
    # ClickHouse mirror.
    Batch("loom.knowledge_sources", (("namespace", "text"), ("name", "text"))),
    Batch("loom.knowledge_source_push", (("namespace", "text"), ("source_id", "text"))),
    Batch("loom.knowledge_mirrors", (("namespace", "text"), ("mirror", "text"))),
    Batch("loom.knowledge_source_retirements", (("namespace", "text"), ("source_id", "text"))),
    Batch("loom.knowledge_source_exclusions", (("namespace", "text"), ("name", "text"))),
    Batch("loom.context_offloads", (("namespace", "text"), ("blob_key", "text"))),
    # The record schemas, with no ClickHouse mirror.
    Batch("loom.record_schemas", (("namespace", "text"), ("name", "text"))),
    # The record of the legal holds; the org's ClickHouse delete removes the holds.
    Batch("loom.legal_holds", (("namespace", "text"), ("hold_no", "integer"))),
    # The record heads; a head's field rows go with it (ON DELETE CASCADE).
    Batch(
        "loom.records",
        tuple((c, "text") for c in ("namespace", "schema_name", "memory_key")),
    ),
    Batch(
        "loom.record_fields",
        (("namespace", "text"), ("record_id", "uuid"), ("field_name", "text")),
    ),
    Batch("loom.org_model_calls", ()),
    Batch("loom.org_embedding_endpoints", (("role", "text"),)),
    Batch("loom.namespace_types", (("namespace", "text"), ("memory_type", "text"))),
    Batch("loom.org_retention", ()),
    Batch("loom.sql_access", (("namespace", "text"), ("user_name", "text"))),
    # The cursor carries `subjects` as text, like every key: an array's text form reads back
    # as the same array.
    Batch(
        "loom.run_reads",
        (
            ("run_key", "text"),
            ("kind", "text"),
            ("namespace", "text"),
            ("incarnation", "bigint"),
            ("audience", "text"),
            ("session_namespace", "text"),
            ("session_id", "text"),
            ("subjects", "text[]"),
        ),
    ),
    Batch(
        "loom.run_read_items",
        (
            ("run_key", "text"),
            ("kind", "text"),
            ("namespace", "text"),
            ("item", "text"),
            ("reader_person", "text"),
            ("delegator", "text"),
            ("incarnation", "bigint"),
            ("audience", "text"),
            ("session_namespace", "text"),
            ("session_id", "text"),
            ("subjects", "text[]"),
        ),
    ),
    # The permission feeds of the org's mirrored sources: cursors, times and ids, which no
    # shard step reads.
    Batch("loom.permission_feeds", (("namespace", "text"), ("source_id", "text"))),
)

# The org-keyed Postgres tables whose rows stay, and why.
PG_ORG_KEPT: dict[str, str] = {
    "loom.scope_generations": "a counter per (org, scope); no content.",
    "loom.cache_generations": (
        "a counter per (org, kind); no content; kept so a generation never climbs back to a "
        "value a process has seen."
    ),
    "loom.tenancy": "the cell holds the org's name, so it never comes free for another cell.",
    "loom.orgs": "the org's tombstone, which the gate refuses.",
    "loom.erasure_ledger": "the erasures a restore runs again; swept after its days.",
    "loom.speaker_erasure_items": (
        "a speaker erasure's write-ahead lists, which a restore's replay of the kept ledger "
        "reads; no content; deleted with its loom.erasure_ledger row."
    ),
    "loom.erased_memories": "deletion evidence, no content; swept to its window.",
    "loom.erased_documents": "deletion evidence, no content; swept to its window.",
    "loom.erased_messages": "deletion evidence, no content; goes with its erasure_ledger row.",
    "loom.authority_mover_scopes": "counts and hashes, truncated at the authority switch.",
    "loom.cell_move_units": "a move's units: counts and hashes, deleted at the move's end.",
    "loom.org_deletions": "the deletion's own record, kept with the tombstone.",
    "loom.code_repos_changes": (
        "the repository registry's last change number per org, no content; kept so a "
        "process that reads after the deletion still drops the org's entries."
    ),
    "loom.governance_outbox": (
        "the governance records of removals, the org's deletion among them, which a restore "
        "replays to take the rows out again; no content."
    ),
}

# The content shards' keys, which the content key step deletes in one transaction before
# any batch, hold keys first (`delete_content_keys`): from its commit no sealed byte of the
# org opens. The org's wraps stay, since they also wrap its memory and journal keys.
CONTENT_KEY_TABLES: tuple[str, ...] = (
    "loom.content_hold_source_keys",
    "loom.content_hold_keys",
    "loom.content_source_keys",
)

# The org-keyed Postgres tables the content steps delete, besides the keys, and why only
# they do (docs/architecture/content-shards.md#deleting-an-org).
PG_ORG_CONTENT: dict[str, str] = {
    "loom.content_namespaces": (
        "the content shard step, once no shard holds a row of the org: each row names where "
        "the org's rows are (`content_directory.forget_org`)."
    ),
    "loom.content_moves": (
        "the content shard step, before the namespaces' rows: a flipped move's row names the "
        "source copy the step waits for (`content_directory.forget_org`)."
    ),
    "loom.content_shards": (
        "the content shard step, once each dedicated database is dropped "
        "(`content_directory.forget_org`)."
    ),
    "loom.content_orgs": (
        "the content shard step, last of the directory: the org's id names its batch logs "
        "and its shards' rows (`content_directory.forget_org`)."
    ),
}

# The batches of keys under the org's wraps: a transaction that deletes some marks the org
# owed a retirement.
_UNDER_WRAPS = {"loom.content_keys", *(t.table for t in content_keys.RETIRED_KEY_TABLES)}

# Published to loom.audit_log by the job itself, then counted with the batches.
PG_ORG_PUBLISHED = "loom.audit_outbox"

# The batches whose deletes a table of keys counts for its rewrite: a retirement row's
# delete deletes the org's wraps.
_REWRITTEN = {
    "loom.content_key_retirements": key_tables.WRAPS,
    key_tables.WRAPS: key_tables.WRAPS,
    key_tables.ANSWER_KEYS: key_tables.ANSWER_KEYS,
}

# The org-keyed ClickHouse tables of the live schema, as `org_in_use` lists them, with their
# engines. A provider transition's copies are left out: they hold only rows copied from a
# listed table, and a cleanup may drop one between the listing and the delete.
_ORG_TABLES_SQL = """
SELECT database, name, engine FROM system.tables
WHERE database IN {dbs:Array(String)}
  AND (endsWith(engine, 'MergeTree') OR engine = 'KeeperMap')
  AND NOT startsWith(name, '.')
  AND NOT startsWith(name, {copy:String})
  AND (database, name) IN (
      SELECT database, table FROM system.columns
      WHERE database IN {dbs:Array(String)} AND name = 'org')
ORDER BY database, name
"""
# A literal in every delete's WHERE: ClickHouse keeps the command's text, so a delete still
# running is found by it (`delete_running`).
_MARK = "'loom.org_delete' = 'loom.org_delete'"
# The one table that takes sequential quorum inserts and may be partitioned by org. A delete
# there can fail its later reads with code 289 (`server.core.schema.quorum_parts` says why), so
# a replicated one loses the org's partition. `alter_sync = 0`: before 26.12 ClickHouse, as
# its source reads (`cleanLastPartNode`; not measured), takes the part's name out of Keeper
# only after its wait for the replicas, and a wait that fails would leave it there.
NAMESPACES = "loom.namespaces"
_DROP_S = 10.0  # not a setting: the least time a drop is given, which is metadata only
# Why an org's drop did not end: its time ran out, ClickHouse refused it, or it was not sent
# or found ClickHouse unable to take it now.
DropEnd = Literal["cut", "refused", "later"]


async def org_tables(*, ch: _CHClient | None = None) -> dict[str, str]:
    """Every class `org` table of the live schema, with its engine, and under the Postgres
    authority, the only one a content writer runs under, `BATCH_LOGS`, last."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        _ORG_TABLES_SQL, {"dbs": databases(), "copy": ch_names.PROVIDER_COPY_PREFIX}
    )
    found = {f"{ch_names.logical(r['database'])}.{r['name']}": str(r["engine"]) for r in rows}
    # A table content shards replace is left out under the Postgres authority: the guard
    # refuses its delete, and the org's documents go with its content shard rows.
    guarded = shard_replaced_tables.guarded()
    skipped = ORG_KEPT.keys() | ORG_STEP.keys() | ORG_DERIVED.keys() | guarded
    tables = {t: e for t, e in found.items() if t not in skipped}
    if pg.enabled():
        tables[BATCH_LOGS] = "MergeTree"
    return tables


_COUNT_SQL = (
    "SELECT org, count() AS n FROM {table} WHERE org IN {{orgs:Array(String)}} GROUP BY org"
)
# The same count on every replica of the cluster bound as `c`, in one statement: the rows
# of an org the replica that holds the most counts. One that does not answer fails it.
_COUNT_ON_REPLICAS_SQL = (
    "SELECT org, max(held) AS n FROM clusterAllReplicas({{c:String}}, view("
    "SELECT org, count() AS held FROM {table} WHERE org IN {{orgs:Array(String)}} "
    "GROUP BY org)) GROUP BY org SETTINGS skip_unavailable_shards = 0"
)


async def count_orgs(
    table: str, orgs: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """The rows each of `orgs` holds in `table`, live or not; orgs with none left out.
    Sequential: a row another replica acknowledged counts. A security mirror is read for
    these orgs alone, whose deliveries step 3 deleted, so its barrier passes at once.
    `NAMESPACES`, whose drop answers before any replica has run it (`_drop_partitions`),
    is counted on every replica (`mutations.replica_cluster`)."""
    ch = ch or _default_client()
    orgs_param = {"orgs": list(orgs)}
    cluster = await mutations.replica_cluster(ch) if table == NAMESPACES else ""
    with pg_mirrors.reading(pg_mirrors.orgs(orgs)):
        if cluster:
            sql = _COUNT_ON_REPLICAS_SQL.format(table=table)
            rows = await ch.query_all(sql, params={**orgs_param, "c": cluster})
        else:
            with sequential_reads():
                rows = await ch.query_all(_COUNT_SQL.format(table=table), params=orgs_param)
    return {str(r["org"]): int(r["n"]) for r in rows if int(r["n"])}


# The job's deletes of a table that some replica has not finished, listed unfinished or
# not listed yet, and why one last failed ('' for none).
_RUNNING_SQL = """
SELECT count() AS n, max(reason) AS reason FROM (
    SELECT anyIf(latest_fail_reason, latest_fail_reason != '') AS reason
    FROM {mutations}
    WHERE database = {{db:String}} AND table = {{name:String}}
      AND position(command, 'loom.org_delete') > 0
    GROUP BY mutation_id
    HAVING countIf(is_done = 0) > 0 OR count() < {servers}
)
"""


async def delete_running(table: str, *, ch: _CHClient | None = None) -> str | None:
    """Why a delete the job issued on `table`, still running on some replica or not listed
    by one yet, last failed ('' while it has not); None when none is running. Every replica
    is asked: one that finished the delete counts none of the org's rows while another
    still holds them."""
    ch = ch or _default_client()
    database, name = ch_names.split_table(table)
    row = await ch.query_one(
        *replicas.read(
            await mutations.replica_cluster(ch), _RUNNING_SQL, {"db": database, "name": name}
        )
    )
    if not row or not int(row["n"]):
        return None
    return str(row["reason"] or "")


async def delete_orgs(
    table: str, engine: str, orgs: Sequence[str], *, wait_s: float, ch: _CHClient | None = None
) -> None:
    """One delete of every row of `orgs` in `table`: a lightweight delete for a wide table
    (`LIGHTWEIGHT_PURGE_TABLES`), a key drop for a KeeperMap table, else a mutation, waited
    for up to `wait_s` (`MutationStillRunning` past it, while it keeps running). A replicated
    `NAMESPACES` partitioned by org loses each org's partition instead (`_drop_partitions`).
    A security mirror's rows go too: org deletion is one of the writers
    `pg_mirrors.publishing` lets reach it. A receipt table's erased markers are written
    first (`removal_markers.mark_erased`)."""
    if table == BATCH_LOGS:
        raise ValueError(f"{BATCH_LOGS} is deleted by its orgs' ids (`delete_batch_logs`)")
    ch = ch or _default_client()
    where = f"org IN {{orgs:Array(String)}} AND {_MARK}"
    params = {"orgs": list(orgs)}
    if table in RECEIPT_TABLES:
        await removal_markers.mark_erased(table, where, params, ch=ch)
    with pg_mirrors.publishing():
        if engine == "KeeperMap":
            await run_keeper_delete(table, where=where, params=params, ch=ch)
        elif table in LIGHTWEIGHT_PURGE_TABLES:
            await run_lightweight_delete(table, where=where, params=params, ch=ch, wait_s=wait_s)
        elif (
            table == NAMESPACES
            and engine.startswith("Replicated")
            and await _one_partition_an_org(ch)
        ):
            await _drop_partitions(orgs, wait_s=wait_s, ch=ch)
        else:
            await run_mutation(
                table, mutation="DELETE", where=where, params=params, ch=ch, wait_s=wait_s
            )


class DropsLeft(Exception):
    """The orgs whose partition drop did not end, each with why. One cut or lost on the way
    leaves no mutation to find, but may still land: the next pass sends the drop of each org
    that still holds rows."""

    def __init__(self, message: str, left: dict[str, DropEnd]) -> None:
        super().__init__(message)
        self.left = left


async def _drop_partitions(orgs: Sequence[str], *, wait_s: float, ch: _CHClient) -> None:
    """Drop the partition of each of `orgs` from `NAMESPACES`, for up to `wait_s`: each drop,
    the client's retries included, in an even share of the time left, one of the shares being
    for the tables after this one. A share is at least `_DROP_S`, which can use up that one,
    and no drop is sent with less left. A drop that fails holds no other org: `DropsLeft`
    names those left, by error, at the end. Each replica removes the rows once
    it reads the drop in the replication log."""
    ends = time.monotonic() + wait_s
    left: dict[str, DropEnd] = {}
    errors: dict[str, list[str]] = {}
    for i, org in enumerate(orgs):
        time_left = ends - time.monotonic()
        if time_left < _DROP_S:
            left |= dict.fromkeys(orgs[i:], "later")
            errors["not sent, too little time left"] = list(orgs[i:])
            break
        try:
            async with asyncio.timeout(max(time_left / (len(orgs) - i + 1), _DROP_S)):
                await ch.execute(
                    "ALTER TABLE loom.namespaces DROP PARTITION {org:String} "
                    "SETTINGS alter_sync = 0, max_partition_size_to_drop = 0",
                    params={"org": org},
                )
        except TimeoutError:
            left[org] = "cut"
            errors.setdefault("did not end in its time", []).append(org)
        except Exception as e:  # noqa: BLE001 — one org's drop must not hold the others
            errors.setdefault(error_line(e), []).append(org)
            if timed_out(e):
                left[org] = "cut"
            else:
                left[org] = "later" if retry_may_pass(e) else "refused"
    if left:
        raise DropsLeft(
            f"{NAMESPACES}: {len(orgs) - len(left)} of {len(orgs)} partition drops ended; "
            + "; ".join(
                f"{error}: {', '.join(map(repr, names))}" for error, names in errors.items()
            ),
            left,
        )


async def _one_partition_an_org(ch: _CHClient) -> bool:
    """Whether the partition key of `NAMESPACES` is `org` itself. Under any other key a
    partition may hold another org's rows, and a drop cannot be undone."""
    database, name = ch_names.split_table(NAMESPACES)
    row = await ch.query_one(
        "SELECT partition_key FROM system.tables "
        "WHERE database = {db:String} AND name = {name:String}",
        params={"db": database, "name": name},
    )
    return row is not None and str(row["partition_key"]) == "org"


async def count_batch_logs(
    ids: Mapping[int, str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """The batch-log rows of each org of `ids` (`org_deletions.content_ids`) that holds any, every
    acknowledged one counted (`ch_writes.read_acknowledged`)."""
    ch = ch or _default_client()
    with decision_reads():  # a short count closes a deletion with rows live
        found = await read_acknowledged(ch, BATCH_LOGS)
        rows = await ch.query_all(
            f"SELECT org_id, count() AS n FROM {BATCH_LOGS} "
            "WHERE org_id IN {org_ids:Array(UInt64)} GROUP BY org_id",
            params={"org_ids": sorted(ids)},
            settings=found or None,
        )
    return {ids[int(r["org_id"])]: int(r["n"]) for r in rows if int(r["n"])}


async def deletion_tables() -> list[str]:
    """The ClickHouse tables an org's deletion counts before it closes: every class `org`
    table (`org_tables`) and the instance transfers' org rows."""
    return [*await org_tables(), "loom.instance_transfer_orgs"]


async def delete_batch_logs(ids: Mapping[int, str], *, wait_s: float) -> None:
    """One lightweight delete of every batch-log row of the orgs of `ids`, by their content
    ids, whose payloads hold their documents' rows
    (docs/architecture/content-writers.md#the-batch-log), waited for up to `wait_s`."""
    await run_lightweight_delete(
        BATCH_LOGS,
        where=f"org_id IN {{org_ids:Array(UInt64)}} AND {_MARK}",
        params={"org_ids": sorted(ids)},
        ch=_default_client(),
        wait_s=wait_s,
    )


async def count_left(table: str, orgs: Sequence[str]) -> dict[str, int]:
    """The rows each of `orgs` holds in `table`, one of `deletion_tables`; orgs with none
    left out. `BATCH_LOGS` is read by the content ids the orgs' deletions kept, every other
    table by its `org` column."""
    if table != BATCH_LOGS:
        return await count_orgs(table, orgs)
    ids = await org_deletions.content_ids(list(orgs))
    return await count_batch_logs(ids) if ids else {}


def _control_stores() -> list[control_state.ControlStore]:
    """The control-state backends that may hold an org's keys: the authority's, and under
    Postgres the ClickHouse one too (`control_state.KeeperControlState`), which keeps the
    keys a move wrote before the deployment moved to the Postgres authority."""
    if pg.enabled():
        return [control_state.control_state(), control_state.KeeperControlState()]
    return [control_state.control_state()]


async def _control_keys(
    org: str, state: control_state.ControlStore
) -> list[control_state.Versioned]:
    """The keys of `state` that name `org`: its decision moves' stamps, each
    `<MOVE_STAMP_PREFIX><org>/<memory id>`. A key under the prefix with a `/` after it is
    another org's, whose name starts with `<org>/`."""
    prefix = f"{MOVE_STAMP_PREFIX}{org}/"
    held = await state.read_prefix(prefix)
    return [v for v in held if "/" not in v.key[len(prefix) :]]


async def delete_control_state(org: str) -> None:
    """Delete the control-state keys that name `org` in each backend that may hold them
    (`_control_stores`, `_control_keys`); one written again since its read is left to the
    count (`control_state_residue`)."""
    for state in _control_stores():
        for held in await _control_keys(org, state):
            await state.delete_if(held.key, held.rev, held.gen)


async def control_state_residue(org: str) -> int:
    """The control-state keys that name `org` left in each backend that may hold them
    (`_control_stores`, `_control_keys`)."""
    return sum([len(await _control_keys(org, state)) for state in _control_stores()])


def bucket_prefix(org: str) -> str:
    """The key prefix every original of `org` in the document bucket sits under."""
    return f"{object_store.root_prefix()}{quote(org, safe='')}/"


def _owned(org: str) -> Any:
    def owned(key: str) -> bool:
        scope = object_store.scope_of(key) or object_store.offload_scope_of(key)
        return scope is not None and scope[0] == org

    return owned


def _prefixes(org: str) -> list[str]:
    """The prefixes `org`'s objects sit under: its originals', and under the Postgres
    authority its context offloads' (`object_store.offload_prefix`)."""
    if pg.enabled():
        return [bucket_prefix(org), object_store.offload_prefix(org)]
    return [bucket_prefix(org)]


async def delete_objects(org: str) -> None:
    """The originals of `org` in the document bucket and, under the Postgres authority, its
    context offloads there (`_prefixes`) and every part of its compiler-tier uploads; none
    with no bucket."""
    if settings.document_s3_bucket:
        await object_store.delete_under(settings.document_s3_bucket, _prefixes(org), _owned(org))
    if bucket := object_store.scip_bucket():
        await object_store.delete_under(
            bucket,
            [object_store.scip_org_prefix(org)],
            lambda key: object_store.in_scip_scope(key, org),
        )


async def object_residue(org: str) -> dict[str, int]:
    """The objects of `org` on the first listing page under each of its prefixes, by
    prefix; a prefix with none is left out."""
    bucket = settings.document_s3_bucket
    if not bucket:
        return {}
    left = {}
    for prefix in _prefixes(org):
        page = await object_store.list_page(bucket, prefix)
        if n := sum(1 for o in page.objects if _owned(org)(o.key)):
            left[prefix] = n
    return left


async def part_residue(org: str) -> int:
    """The compiler-tier upload parts of `org` on the first listing page under its prefix;
    none outside the Postgres authority, which keeps them in ClickHouse."""
    bucket = object_store.scip_bucket()
    if not bucket:
        return 0
    page = await object_store.list_page(bucket, object_store.scip_org_prefix(org))
    return sum(1 for o in page.objects if object_store.in_scip_scope(o.key, org))


def _next_keys(batch: Batch, after: Sequence[str] | None) -> str:
    """The query of the keys of the next rows of one org ($1, at most $2) in `batch`'s
    table, past the key `after` ($3...), in key order. Postgres estimates a row comparison
    by its first column alone, so past a cursor in the org's last namespace it expects
    almost no row. On most tables that is harmless: the primary key gives the order, and
    the low estimate keeps the delete's join to index lookups. The journal is partitioned
    by time, and there the planner would sort every row of the org left, on each batch.
    Its cursor is a subquery's row instead, past which the planner expects a third of the
    rows and merges the partitions' keys from the cursor on."""
    cols = ", ".join(k for k, _ in batch.keys)
    past = ""
    if after is not None:
        cursor = ", ".join(f"${n + 3}::text::{t}" for n, (_, t) in enumerate(batch.keys))
        if batch.table == "loom.memory_journal":
            cursor = f"SELECT {cursor}"
        past = f" AND ({cols}) > ({cursor})"
    return f"SELECT {cols} FROM {batch.table} WHERE org = $1{past} ORDER BY org, {cols} LIMIT $2"


def _batch_sql(batch: Batch, after: Sequence[str] | None) -> str:
    """The statement that deletes the next rows of one org ($1, at most $2) in `batch`'s
    table, past the key `after` ($3...), and answers how many, the largest lease left of a
    delivery among them, and the last key, as text. A memory delivery owing its audit row
    moves the row, read from the journal row it points at, to the outbox ($B, the insert
    bound), as an erasure does."""
    keys = [k for k, _ in batch.keys]
    if not keys:
        return (
            f"WITH gone AS (DELETE FROM {batch.table} WHERE org = $1 AND $2 > 0 RETURNING 1) "
            "SELECT count(*) AS n, NULL::float8 AS left_s, NULL::text[] AS last FROM gone"
        )
    last = (
        f"(SELECT ARRAY[{', '.join(f'{k}::text' for k in keys)}] FROM batch "
        f"ORDER BY {', '.join(f'{k} DESC' for k in keys)} LIMIT 1)"
    )
    pick = f"batch AS ({_next_keys(batch, after)})"
    joined = " AND ".join(f"d.{k} = b.{k}" for k in keys)
    if batch.table == "loom.memory_deliveries":
        bound = f"${len(keys) + 3 if after is not None else 3}"
        return (
            f"WITH {pick}, "
            f"gone AS (DELETE FROM loom.memory_deliveries d USING batch b WHERE d.org = $1 "
            f"AND {joined} RETURNING d.org, d.namespace, d.seq, d.committed_at, d.targets, "
            f"{pg.LEASE_LEFT_S} AS left_s), "
            "held AS (SELECT gone.*, j.payload->'audit' AS audit FROM gone "
            "LEFT JOIN loom.memory_journal j ON (j.org, j.namespace, j.seq, j.committed_at) "
            "= (gone.org, gone.namespace, gone.seq, gone.committed_at)), "
            "outbox AS (INSERT INTO loom.audit_outbox (org, namespace, row_hash, audit, due_at) "
            "SELECT org, namespace, audit->>'row_hash', audit, "
            f"now() + make_interval(secs => greatest(left_s, 0) + {bound}) FROM held "
            f"WHERE targets & {AUDIT_ROW} <> 0 AND audit IS NOT NULL ON CONFLICT DO NOTHING) "
            "SELECT (SELECT count(*) FROM gone) AS n, (SELECT max(left_s) FROM gone) AS left_s, "
            f"{last} AS last"
        )
    lease = pg.LEASE_LEFT_S if batch.leased else "NULL::float8"
    return (
        f"WITH {pick}, "
        f"gone AS (DELETE FROM {batch.table} d USING batch b WHERE d.org = $1 AND {joined} "
        f"RETURNING {lease} AS left_s) "
        "SELECT (SELECT count(*) FROM gone) AS n, (SELECT max(left_s) FROM gone) AS left_s, "
        f"{last} AS last"
    )


# `memory_deliveries.targets`' audit-row bit (`pg_memory.AUDIT_ROW`).
AUDIT_ROW = 4


async def delete_pg_batch(
    conn: Any, org: str, batch: Batch, after: Sequence[str] | None, limit: int
) -> tuple[int, float | None, list[str] | None]:
    """One batch of `org`'s rows in `batch`'s table on `conn`, inside the caller's
    transaction, which `election_fence.transaction()` opened: the rows deleted, the largest
    lease a removed delivery had left (None for none), and the last key deleted, the next
    batch's `after` (None once none was)."""
    args: list[Any] = [org, limit, *(after or [])]
    if batch.table == "loom.memory_journal":
        # A partition drop copies a late-stamped row of any org forward under a share lock
        # on it, in key order (`pg_journal._lock_late`). The batch locks its own rows first,
        # in that order: a copy under way commits before the delete reads, so it is in this
        # batch or past it, and a later one waits for this commit and copies nothing. No
        # marker lock is needed: the deliveries and unconfirmed batches ran before this one,
        # so the drop's other copies find nothing of the org. The count keeps the keys on
        # the server.
        lock = f"SELECT count(*) FROM ({_next_keys(batch, after)} FOR UPDATE) k"
        await conn.execute(lock, *args)
    if batch.table == "loom.memory_deliveries":
        args.append(pg.insert_bound_s())
    row = await conn.fetchrow(_batch_sql(batch, after), *args)
    if row["n"] and batch.table == pg_code_repos.TABLE:
        # Marked, so every process drops the org's entries and tokens at its next read.
        await pg_code_repos.mark(conn, org)
    if row["n"] and batch.table in _UNDER_WRAPS:
        await content_keys.mark_deleted(conn, org)
    if row["n"] and batch.table in _REWRITTEN:
        # The table owes a rewrite, which drops the org's rows from its file.
        await key_tables.count_delete(conn, _REWRITTEN[batch.table])
    left = None if row["left_s"] is None else float(row["left_s"])
    last = None if row["last"] is None else [str(v) for v in row["last"]]
    return int(row["n"]), left, last


async def outbox_pending(org: str) -> int:
    """The audit rows of `org` its outbox may still publish: a parked row never does, and
    the count names it."""
    n: int = await pg.fetchval(
        f"SELECT count(*) FROM {PG_ORG_PUBLISHED} WHERE org = $1 AND due_at < 'infinity'", org
    )
    return n


async def pg_counts(org: str) -> dict[str, int]:
    """The rows `org` still holds in each batch table, the outbox, the content keys and the
    content directory, and, by the content id its deletion kept, its content writer lease
    rows; those with none left out."""
    tables = [b.table for b in PG_ORG_BATCHES]
    tables += [PG_ORG_PUBLISHED, *CONTENT_KEY_TABLES, *PG_ORG_CONTENT]
    sql = " UNION ALL ".join(
        f"SELECT '{t}' AS t, count(*) AS n FROM {t} WHERE org = $1" for t in tables
    )
    rows = await pg.fetch(sql, org)
    found = {f"pg:{r['t']}": int(r["n"]) for r in rows if int(r["n"])}
    for org_id in await org_deletions.content_ids([org]):
        held = await pg.fetchval(
            "SELECT count(*) FROM loom.leases WHERE starts_with(name, $1)",
            f"{content_directory.WRITER_LEASE}:{org_id}:",
        )
        if held:
            found["pg:loom.leases"] = int(held)
    return found


async def delete_content_keys(conn: Any, org: str) -> int:
    """The content key step's deletes, in the caller's transaction: every row of `org` in
    `CONTENT_KEY_TABLES`, in order, and the org marked owed a retirement of its wraps
    (`content_keys.mark_deleted`), as main's key batches mark it. The rows deleted."""
    n = 0
    for table in CONTENT_KEY_TABLES:
        status = await conn.execute(f"DELETE FROM {table} WHERE org = $1", org)
        n += int(str(status).rsplit(" ", 1)[-1])
    if n:
        await content_keys.mark_deleted(conn, org)
    return n
