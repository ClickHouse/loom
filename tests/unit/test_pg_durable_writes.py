"""The Postgres writes a failover must not lose, and the census of the others.

A statement sent outside a transaction commits on its own, and `server.core.pg` reports its
failure as not committed, a commit whose answer was lost included. `pg.transaction` and
`pg.execute_in_transaction` report that commit `outcome_unknown`. So a setting, a
credential, a grant or a record is written in a transaction, and a single statement writes
only what a failover may lose.

The census lists, in `SITES`, every function under `server/` that sends a statement through
a single-statement helper of `pg` (`SINGLE`) when that statement writes, or when the scan
cannot read it: the helper handed on as a value, a statement the function is given, or a
statement on `pg.connection()`. In `pg` itself only a statement that writes is a site.
Each entry says what the function writes:

- a kind of `LOSABLE`, with the reason that kind may be lost;
- `durable`: a write a failover must not lose that is still sent alone, so its lost commit
  answer is reported as not committed. These entries only go (`DURABLE_SENT_ALONE`): such a
  write moves into `pg.transaction()` or `pg.execute_in_transaction`;
- `reads`: an unread statement that writes nothing.

A statement is read through string literals, module constants (imported ones too), the
function's own assignments and loops, the attributes its class assigns, what a called
function of `server/` returns and, for a parameter, what the callers in the same module
pass. A new site fails until it is listed.

What the census does not see, and a review of the change has to:

- a statement added to a function already listed, or sent on the connection of a
  `pg.connection()` block: an entry names a function, not its statements;
- a part of a statement the scan cannot read beside parts it can (a name formatted in, a
  list joined): the statement counts by the parts read;
- a write that holds no keyword of `_WRITES` in capitals, such as an SQL function that
  writes;
- a helper reached otherwise than by its imported name or as an attribute of `pg`
  (`getattr`);
- a statement on a session that is not pooled (`pg.dedicated`, `pg.lock_session`,
  `pg.migration_session`), which is no single-statement helper.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from server.auth import org_connections, org_issuers, org_scim_tokens
from server.core import pg, pg_model_calls, pg_org_retention
from tests.unit.pg_pool_fake import LostAnswers, pooled

ROOT = Path(__file__).resolve().parents[2]
PG = "server/core/pg.py"
# The helpers of `pg` that send one statement on a pooled connection outside a transaction.
SINGLE = ("execute", "fetch", "fetchrow", "fetchval", "fetch_rows")
# The helpers of `pg` that send their statement in a transaction.
IN_TRANSACTION = ("execute_in_transaction", "fetchrow_reset")

# Why a failover may lose each kind of single-statement write.
LOSABLE = {
    "lease": "it runs out, and its holder or another takes it again",
    "claim": "the work or the name is claimed again, and a stray claim expires or is swept",
    "queue": "the state of a job or a delivery, which is claimed and run again",
    "sweep": "a deletion of expired, settled or erased rows, which the next pass repeats",
    "counter": "a count, a rate limit's state or a usage mark",
    "cursor": "a position or a mark its writer sets again",
    "copy": "a row computed from other stored rows or by a run that repeats",
    "partition": "a table of the journal, which the pass that finds it missing adds again",
}

# How many `durable` entries `SITES` holds. It only goes down.
DURABLE_SENT_ALONE = 39

SITES: dict[str, str] = {
    "server/auth/aliases.py::_rows_in_postgres": (
        "reads: the subject's alias rows, on the caller's connection when given"
    ),
    "server/auth/org_rows.py::OrgRows._read_enabled_orgs": (
        "reads: the statement its table module gives it"
    ),
    "server/auth/org_rows.py::OrgRows.rows": "reads: the statement its table module gives it",
    "server/auth/pg_alias_rows.py::accounts": (
        "reads: alias rows, on the caller's connection when given"
    ),
    "server/auth/pg_alias_rows.py::held": (
        "reads: alias rows, on the caller's connection when given"
    ),
    "server/auth/pg_attempts.py::expire": "sweep",
    "server/auth/pg_attempts.py::insert": "counter: a sign-in attempt a rate limit counts",
    "server/auth/pg_attempts.py::record_held": "counter: a sign-in attempt a rate limit counts",
    "server/auth/pg_attempts.py::take": "counter: a sign-in attempt a rate limit counts",
    "server/auth/pg_claims.py::copy_rows": "claim: sign-in state in flight, which expires",
    "server/auth/pg_claims.py::create": "claim: sign-in state in flight, which expires",
    "server/auth/pg_claims.py::drop": "claim: sign-in state in flight, which expires",
    "server/auth/pg_claims.py::expire": "sweep",
    "server/auth/pg_claims.py::replace": "claim: sign-in state in flight, which expires",
    "server/auth/pg_keyring.py::insert": "durable: a signing key",
    "server/auth/pg_keyring.py::record_root": "durable: a signing key",
    "server/auth/pg_keyring.py::retire": "durable: a signing key",
    "server/auth/pg_oauth_store.py::expire": "sweep",
    "server/auth/pg_oauth_store.py::expire_used_clients": "sweep",
    "server/auth/pg_oauth_store.py::mark_client_used": (
        "counter: the mark that a sign-in used the client"
    ),
    "server/auth/pg_oauth_store.py::owe_revocation": "durable: a session's owed revocation",
    "server/auth/pg_oauth_store.py::save_client": (
        "claim: a client registration, which expires unused"
    ),
    "server/auth/pg_oauth_store.py::save_refresh_grant": "durable: a refresh grant",
    "server/auth/pg_revocation.py::expire": "sweep",
    "server/auth/pg_revocation.py::full_read": "reads: the revocation list at one snapshot",
    "server/auth/pg_revocation.py::write": "durable: a revocation",
    "server/auth/pg_scim.py::upsert": "durable: a provisioned user",
    "server/auth/pg_service_accounts.py::revoke": "durable: a service account",
    "server/auth/pg_service_accounts.py::set_lineage": "durable: a service account",
    "server/auth/pg_service_accounts.py::upsert": "durable: a service account",
    "server/auth/tenancy.py::ensure_held": "durable: the cell's record that it holds the org",
    "server/cli/authority_mover.py::_check_unmarked": "reads: whether Postgres holds copied rows",
    "server/cli/authority_mover.py::bind_postgres": (
        "reads: the held authority and copy; its transaction binds them"
    ),
    "server/cli/authority_mover.py::status": "reads: the held authority and copy",
    "server/cli/cell_prepare.py::delete_nonces._postgres": (
        "claim: a probe's nonce, which a run that finds it left names"
    ),
    "server/cli/cell_prepare.py::write_nonces": (
        "claim: a probe's nonce, which a run that finds it left names"
    ),
    "server/code/store/index/pg_paths_jobs.py::drop_unrecorded": "queue",
    "server/code/store/index/pg_paths_jobs.py::hand_back": "queue",
    "server/code/store/index/pg_scip_jobs.py::begin_part": "queue",
    "server/code/store/index/pg_scip_jobs.py::hand_back": "queue",
    "server/code/store/pg_coverage_watches.py::expire": "sweep",
    "server/code/store/pg_coverage_watches.py::mark_delivered": "queue",
    "server/code/store/pg_coverage_watches.py::unwatch": (
        "claim: a watch, which a repeat finds or makes again and which expires"
    ),
    "server/code/store/pg_coverage_watches.py::watch": (
        "claim: a watch, which a repeat finds or makes again and which expires"
    ),
    "server/core/content_deliveries.py::discard": "lease",
    "server/core/content_deliveries.py::open_rows": "lease",
    "server/core/content_deliveries.py::sweep_expired": "sweep",
    "server/core/idempotency.py::_pg_release": "lease",
    "server/core/idempotency.py::_pg_renew": "lease",
    "server/core/idempotency.py::sweep_expired": "sweep",
    "server/core/instances.py::_sweep_postgres": "sweep",
    "server/core/instances.py::read_carried_participants": (
        "reads: instance rows, on the caller's connection when given"
    ),
    "server/core/instances.py::read_cell_rows": (
        "reads: instance rows, on the caller's connection when given"
    ),
    "server/core/jobs.py::claim_spread": "queue",
    "server/core/jobs.py::complete_many": "queue",
    "server/core/jobs.py::delete_ids": "sweep",
    "server/core/jobs.py::delete_quiet": "sweep",
    "server/core/jobs.py::erase_finished": "sweep",
    "server/core/jobs.py::fail_many": "queue",
    "server/core/jobs.py::sweep": "sweep",
    "server/core/jobs.py::sweep_enqueued": "sweep",
    "server/core/jobs.py::sweep_expired": "sweep",
    "server/core/leases.py::RowLease._delete_wave": "lease",
    "server/core/leases.py::RowLease._take_asking": "lease",
    "server/core/leases.py::RowLease._try_take": "lease",
    "server/core/leases.py::_Rows.release_as": "lease",
    "server/core/leases.py::_Rows.sweep": "sweep",
    "server/core/org_admins.py::_grant": "durable: an org admin's grant",
    "server/core/org_admins.py::revoke": (
        "durable: an org admin's revocation, through the helper it hands on"
    ),
    "server/core/pg_control_state.py::PgControlState.cas": (
        "durable: a feature's versioned control row"
    ),
    "server/core/pg_control_state.py::PgControlState.create": (
        "durable: a feature's versioned control row"
    ),
    "server/core/pg_control_state.py::PgControlState.delete_if": (
        "durable: a feature's versioned control row"
    ),
    "server/core/pg_cursors.py::put": "cursor",
    "server/core/pg_generations.py::send": (
        "copy: a cache notice, which the readers' timed reload covers"
    ),
    "server/core/pg_groups.py::memberships": "reads: an org's memberships at one snapshot",
    "server/core/pg_instances.py::prune": "sweep",
    "server/core/pg_mirrors.py::_send_block": "queue",
    "server/core/pg_mirrors.py::_settle": "queue",
    "server/core/pg_mirrors.py::rebuild": (
        "sweep: a rebuild's deliveries, which the rebuild repeats"
    ),
    "server/core/pg_mirrors.py::release_parked": "queue",
    "server/core/pg_mirrors.py::send_pass": "queue",
    "server/core/scan_slots.py::_Account._claim_or_renew": "lease",
    "server/core/scan_slots.py::_claim_row": "lease",
    "server/core/scan_slots.py::_send_release": "lease",
    "server/core/store/governance_outbox.py::insert_pg": (
        "durable: a governance journal record; a failure refuses the change it records"
    ),
    "server/core/upstream_budget.py::_PgBudgets.write": "counter",
    "server/core/usage_counts.py::uncount": "counter",
    "server/core/vectors/index/pg_state.py::_write_layered": (
        "queue: a request the index audit acts on, which a repeat writes again"
    ),
    "server/core/vectors/index/pg_state.py::delete_build_row": (
        "queue: a request the index audit acts on, which a repeat writes again"
    ),
    "server/core/vectors/index/pg_state.py::write_method": (
        "durable: a namespace's vector search method"
    ),
    "server/core/vectors/index/pg_state.py::write_purge": (
        "queue: a request the index audit acts on, which a repeat writes again"
    ),
    "server/core/vectors/index/pg_state.py::write_purge_due": (
        "queue: a request the index audit acts on, which a repeat writes again"
    ),
    "server/core/vectors/index/pg_state.py::write_reset": (
        "queue: a request the index audit acts on, which a repeat writes again"
    ),
    "server/core/vectors/index/pg_state.py::write_reset_every_index": (
        "queue: a request the index audit acts on, which a repeat writes again"
    ),
    "server/core/vectors/index/pg_state.py::write_restore_reset": (
        "queue: a request the index audit acts on, which a repeat writes again"
    ),
    "server/erasure/app/ledger_reads.py::evidence_erased": (
        "reads: the erasure evidence at one snapshot"
    ),
    "server/erasure/store/org_deletions.py::reopen": "durable: an org deletion's record",
    "server/erasure/store/org_deletions.py::reopen_completed_since": (
        "durable: an org deletion's record"
    ),
    "server/erasure/store/org_deletions.py::save": "durable: an org deletion's record",
    "server/erasure/store/org_deletions.py::start": "durable: an org deletion's record",
    "server/erasure/store/pg_ledger.py::_upsert": "durable: an erasure ledger record",
    "server/erasure/store/pg_ledger.py::abandon": "durable: an erasure ledger record",
    "server/erasure/store/pg_ledger.py::complete": "durable: an erasure ledger record",
    "server/erasure/store/pg_ledger.py::forget": "durable: an erasure ledger record",
    "server/erasure/store/pg_ledger.py::record": "durable: an erasure ledger record",
    "server/erasure/store/pg_ledger.py::reopen": "durable: an erasure ledger record",
    "server/erasure/store/pg_ledger.py::sweep": "sweep",
    "server/erasure/store/pg_ledger.py::unfinished_reaching": (
        "reads: the unfinished erasures, on the caller's connection when given"
    ),
    "server/erasure/store/pg_ledger.py::unmark_steps": "durable: an erasure ledger record",
    "server/erasure/store/speaker_items.py::_insert_pg": "durable: a speaker erasure's item",
    "server/erasure/store/steps_pg.py::delete_catalog_rows_naming": (
        "sweep: an erasure step's deletes, which the step repeats"
    ),
    "server/erasure/store/steps_pg.py::delete_user_catalog_rows": (
        "sweep: an erasure step's deletes, which the step repeats"
    ),
    "server/identity/app/identity_reindex.py::_postgres_page": (
        "reads: a page of the table it copies"
    ),
    "server/identity/store/org_replica.py::mark_backfilled": (
        "cursor: a one-way mark of the org registry, which its writer sets again"
    ),
    "server/identity/store/org_replica.py::require": (
        "cursor: a one-way mark of the org registry, which its writer sets again"
    ),
    "server/identity/store/pg_invites.py::expire": "sweep",
    "server/identity/store/pg_invites.py::put": "durable: a namespace invite",
    "server/identity/store/pg_transfers.py::fail": "queue",
    "server/knowledge/store/pg_blobs.py::delete_uploads": (
        "copy: an original's catalog row or upload record, which a re-upload restamps"
    ),
    "server/knowledge/store/pg_blobs.py::forget_uploads": (
        "copy: an original's catalog row or upload record, which a re-upload restamps"
    ),
    "server/knowledge/store/pg_blobs.py::put": (
        "copy: an original's catalog row or upload record, which a re-upload restamps"
    ),
    "server/knowledge/store/pg_blobs.py::record_upload": (
        "copy: an original's catalog row or upload record, which a re-upload restamps"
    ),
    "server/knowledge/store/pg_blobs.py::switch_to": (
        "copy: an original's catalog row or upload record, which a re-upload restamps"
    ),
    "server/knowledge/store/pg_blobs.py::unwrite": (
        "copy: an original's catalog row or upload record, which a re-upload restamps"
    ),
    "server/knowledge/store/pg_conversation_states.py::clock_us": (
        "reads: the Postgres clock, on the caller's connection when given"
    ),
    "server/knowledge/store/pg_conversation_states.py::delete_older": "sweep",
    "server/knowledge/store/pg_conversation_states.py::mark": "cursor",
    "server/knowledge/store/pg_conversation_states.py::read_by_keys": (
        "reads: conversation states, on the caller's connection when given"
    ),
    "server/knowledge/store/pg_corrections.py::_snapshot": "reads: the corrections at one snapshot",
    "server/knowledge/store/pg_documents.py::claim_due": "queue",
    "server/knowledge/store/pg_documents.py::complete": "queue",
    "server/knowledge/store/pg_documents.py::complete_own": "queue",
    "server/knowledge/store/pg_documents.py::failed": "queue",
    "server/knowledge/store/pg_documents.py::hold_for_republish": "queue",
    "server/knowledge/store/pg_documents.py::hold_heads": "queue",
    "server/knowledge/store/pg_documents.py::release": "queue",
    "server/knowledge/store/pg_documents.py::release_held": "queue",
    "server/knowledge/store/pg_documents.py::sweep_erasure_evidence": "sweep",
    "server/knowledge/store/pg_documents.py::sweep_settled": "sweep",
    "server/knowledge/store/pg_jobs.py::expire": "sweep",
    "server/knowledge/store/pg_knowledge_mirrors.py::write": "durable: a namespace's mirrors",
    "server/knowledge/store/pg_mirror_latch.py::read": "reads: the mirror latch",
    "server/knowledge/store/pg_source_exclusions.py::write": "durable: a source's exclusions",
    "server/knowledge/store/pg_source_push.py::put": "durable: a source's push registration",
    "server/knowledge/store/pg_source_retirements.py::finish": "queue",
    "server/knowledge/store/pg_source_retirements.py::put": "queue",
    "server/knowledge/store/pg_sources.py::erase_connected_owner": (
        "sweep: an erasure's deletes, which the erasure repeats"
    ),
    "server/knowledge/store/pg_sources.py::erase_worker_accounts": (
        "sweep: an erasure's deletes, which the erasure repeats"
    ),
    "server/knowledge/store/pg_sources.py::erase_worker_owner": (
        "sweep: an erasure's deletes, which the erasure repeats"
    ),
    "server/knowledge/store/pg_sources.py::invalidate_crawl_approvals": (
        "durable: an org's crawl approvals withdrawn"
    ),
    "server/knowledge/store/pg_sources.py::reseal_crawl_approval": (
        "copy: the same approval sealed again, only while the row holds what was read"
    ),
    "server/knowledge/store/pg_sources.py::upsert": (
        "durable: a source's registration, when no transaction is given"
    ),
    "server/knowledge/store/pg_suites.py::_fetch": (
        "reads: the read each caller in its module gives it, on the caller's connection when given"
    ),
    "server/knowledge/store/pg_threads.py::fetch_heads": (
        "reads: thread heads, on the caller's connection when given"
    ),
    "server/knowledge/store/pg_threads.py::restart_walk": "cursor",
    "server/knowledge/store/pg_uploads.py::expire": "sweep",
    "server/memory/store/graph_projections.py::PostgresLayout.begin": (
        "claim: a projection's in-flight marker, which goes stale"
    ),
    "server/memory/store/graph_projections.py::PostgresLayout.end": (
        "claim: a projection's in-flight marker, which goes stale"
    ),
    "server/memory/store/graph_projections.py::PostgresLayout.note_writes": (
        "counter: a namespace's write generation"
    ),
    "server/memory/store/pg_calibration.py::upsert_embedder": "copy",
    "server/memory/store/pg_calibration.py::upsert_namespace": "copy",
    "server/memory/store/pg_context_offloads.py::delete_heads": "sweep",
    "server/memory/store/pg_context_offloads.py::refresh": (
        "copy: a repeated offload's head, which the repeat writes again"
    ),
    "server/memory/store/pg_context_offloads.py::sweep_expired": "sweep",
    "server/memory/store/pg_delete_checks.py::close": "queue",
    "server/memory/store/pg_extraction_jobs.py::retry_own": "queue",
    "server/memory/store/pg_extraction_jobs.py::take_turn": "queue",
    "server/memory/store/pg_journal.py::add_partition": "partition",
    "server/memory/store/pg_journal.py::trim_redactions": "sweep",
    "server/memory/store/pg_learnings.py::_fetch": (
        "reads: the read each caller in its module gives it, on the caller's connection when given"
    ),
    "server/memory/store/pg_memory.py::_read": (
        "reads: the read each caller in its module gives it"
    ),
    "server/memory/store/pg_memory.py::claim_due": "queue",
    "server/memory/store/pg_memory.py::claim_outbox": "queue",
    "server/memory/store/pg_memory.py::delete_markers": "sweep",
    "server/memory/store/pg_memory.py::drop_outbox": "queue",
    "server/memory/store/pg_memory.py::fail_outbox": "queue",
    "server/memory/store/pg_memory.py::fold_usage": "counter",
    "server/memory/store/pg_memory.py::hand_over": "queue",
    "server/memory/store/pg_memory.py::hold_back": "queue",
    "server/memory/store/pg_memory.py::record_failure": "queue",
    "server/memory/store/pg_memory.py::release": "queue",
    "server/memory/store/pg_memory.py::release_parked": "queue",
    "server/memory/store/pg_memory.py::release_unanswered": "queue",
    "server/memory/store/pg_memory.py::renew": "queue",
    "server/memory/store/pg_memory.py::revisions_since": "reads: the revisions a mirror lacks",
    "server/memory/store/pg_memory.py::sweep_erasure_evidence": "sweep",
    "server/memory/store/pg_memory.py::sweep_settled": "sweep",
    "server/memory/store/pg_memory.py::sweep_staged": "sweep",
    "server/memory/store/pg_projection_repairs.py::due_now": "queue",
    "server/memory/store/pg_projection_repairs.py::resolve": "queue",
    "server/memory/store/pg_record_schemas.py::approve": "durable: a record schema",
    "server/memory/store/pg_record_schemas.py::propose": "durable: a record schema",
    "server/memory/store/pg_record_schemas.py::register": "durable: a record schema",
    "server/memory/store/pg_webhook_jobs.py::give_up": "queue",
    "server/memory/store/records_copy.py::heads_of_keys": (
        "reads: record heads, on the caller's connection when given"
    ),
    "server/memory/store/refusals.py::refused_values": "reads: the refused values at one snapshot",
    "server/memory/store/refusals.py::refused_values_many": (
        "reads: the refused values at one snapshot"
    ),
    "server/memory/store/summary_sources.py::_send_delivered": "queue",
    "server/tasks/store/inbox_notices.py::claim": "claim",
    "server/tasks/store/inbox_notices.py::release": "claim",
    "server/tasks/store/pg_run_claims.py::claim": "claim",
    "server/tasks/store/pg_run_claims.py::release": "claim",
    "server/tasks/store/pg_task_outbox.py::claim": "queue",
    "server/tasks/store/pg_task_outbox.py::count_refusal": "queue",
    "server/tasks/store/pg_task_outbox.py::delete_sent": "queue",
    "server/tasks/store/pg_tasks.py::delete_ended": "sweep",
    "server/tasks/store/pg_tasks.py::raise_seq": "counter: the task sequence, only ever raised",
}


# -- the helper ----------------------------------------------------------------------------


class _Statement(Exception):
    sqlstate = "57014"  # a statement timeout


async def test_one_statement_in_a_transaction_reports_a_lost_commit_answer_as_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = LostAnswers()
    pooled(monkeypatch, conn)
    with pytest.raises(pg.PostgresUnavailableError) as alone:
        await pg.execute("UPDATE t SET a = 1")
    assert alone.value.extra["outcome_unknown"] is False
    with pytest.raises(pg.PostgresUnavailableError) as held:
        await pg.execute_in_transaction("UPDATE t SET a = $1", 2)
    assert held.value.extra["outcome_unknown"] is True and pg.may_have_committed(held.value)
    assert conn.landed == ["UPDATE t SET a = 1", "UPDATE t SET a = $1"]


async def test_one_statement_in_a_transaction_answers_its_status_and_rolls_back_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Conn(LostAnswers):
        async def commit(self) -> None:
            self.landed += self._open or []

        async def execute(self, sql: str, *args: Any) -> str:
            if sql == "fails":
                raise _Statement
            return await super().execute(sql, *args)

    conn = _Conn()
    pooled(monkeypatch, conn)
    assert await pg.execute_in_transaction("DELETE FROM t WHERE a = $1", 1) == "UPDATE 1"
    with pytest.raises(pg.PostgresUnavailableError) as failed:
        await pg.execute_in_transaction("fails")
    assert failed.value.extra["outcome_unknown"] is False
    assert conn.landed == ["DELETE FROM t WHERE a = $1"]


# -- the writes behind org.sso.*, org.issuers.*, org.scim.*, org.set_retention and
# org.set_model_calls ---------------------------------------------------------------------

_ID = "7d1d0a51-0000-4000-8000-000000000001"
_AT = datetime(2020, 1, 1, tzinfo=UTC)
_CONNECTION = {
    "org": "acme",
    "connection_id": _ID,
    "issuer": "https://idp.acme.example",
    "client_id": "client",
    "client_secret_sealed": "",
    "email_domains": [],
    "jit_role": "writer",
    "admin_group": "admins",
    "enabled": True,
    "version": 1,
}
_ISSUER = {
    "org": "acme",
    "issuer": "https://chat.acme.example",
    "jwks_url": "https://chat.acme.example/keys",
    "audiences": [],
    "enabled": True,
    "version": 1,
    "required_claims": {},
}
_RETENTION = {
    "org": "acme",
    "retention_days": 30,
    "retention_changed_at": _AT,
    "retention_lowered_at": _AT,
    "retention_lengthened_at": _AT,
    "updated_by": "admin",
    "updated_at": _AT,
}
_MODEL_CALLS = {
    "org": "acme",
    "enabled": False,
    "reason": "",
    "updated_by": "admin",
    "updated_at": _AT,
    "locked": False,
    "locked_by": "",
}


def _connection_fields(**fields: Any) -> dict[str, Any]:
    left = {"issuer": None, "client_id": None, "email_domains": None, "jit_role": None}
    return {**left, "client_secret": "", "admin_group": None, "enabled": None, **fields}


_NEW_CONNECTION = _connection_fields(
    issuer="https://idp.acme.example",
    client_id="client",
    client_secret="made-up",
    email_domains=[],
    jit_role="writer",
    admin_group="admins",
    enabled=True,
)
# Each write, the row its statement returns and the statement that must have landed.
_WRITES_OF_SETTINGS: dict[str, tuple[Callable[[], Awaitable[Any]], Any, str]] = {
    "org.sso.set, a new connection": (
        lambda: org_connections.write("acme", "", **_NEW_CONNECTION),
        _CONNECTION,
        org_connections._INSERT,
    ),
    "org.sso.set, a change": (
        lambda: org_connections.write("acme", _ID, **_connection_fields(enabled=False)),
        _CONNECTION,
        org_connections._UPDATE,
    ),
    "org.sso.delete": (
        lambda: org_connections.delete("acme", _ID),
        None,
        org_connections._DELETE,
    ),
    "org.issuers.set, a change with no key URL": (
        lambda: org_issuers.write(
            "acme",
            _ISSUER["issuer"],
            jwks_url=None,
            audiences=None,
            enabled=False,
            required_claims=None,
        ),
        _ISSUER,
        org_issuers._UPDATE,
    ),
    "org.issuers.delete": (
        lambda: org_issuers.delete("acme", _ISSUER["issuer"]),
        None,
        org_issuers._DELETE,
    ),
    "org.scim.issue": (
        lambda: org_scim_tokens.issue("acme"),
        None,
        "INSERT INTO loom.org_scim_tokens (org, token_hash) VALUES ($1, $2)",
    ),
    "org.scim.revoke, one token": (
        lambda: org_scim_tokens.revoke("acme", "0" * 64),
        None,
        org_scim_tokens._REVOKE_ONE,
    ),
    "org.scim.revoke, every token": (
        lambda: org_scim_tokens.revoke("acme", ""),
        None,
        org_scim_tokens._REVOKE_ALL,
    ),
    "org.set_retention": (
        lambda: pg_org_retention.write(_RETENTION),
        None,
        pg_org_retention._UPSERT,
    ),
    "org.set_model_calls": (
        lambda: pg_model_calls.write(_MODEL_CALLS),
        None,
        pg_model_calls._UPSERT,
    ),
}


@pytest.fixture
def _kept_copies() -> Iterator[None]:
    """The writers note their change in this process's copies of the rows."""
    yield
    for store in (org_connections._STORE, org_issuers._STORE):
        store.cache.clear()
        store.index._reset_for_tests(None, read_age_s=None, due_in_s=0)
    org_scim_tokens._INDEX._reset_for_tests(None, read_age_s=None, due_in_s=0)


@pytest.mark.parametrize("op", sorted(_WRITES_OF_SETTINGS))
async def test_a_setting_whose_commit_answer_was_lost_is_reported_unknown_and_is_in_force(
    monkeypatch: pytest.MonkeyPatch, _kept_copies: None, op: str
) -> None:
    write, row, statement = _WRITES_OF_SETTINGS[op]
    conn = LostAnswers(row)
    pooled(monkeypatch, conn)
    with pytest.raises(pg.PostgresUnavailableError) as raised:
        await write()
    assert conn.landed == [statement]
    assert raised.value.status_code == 503
    assert raised.value.extra["outcome_unknown"] is True


async def test_an_issue_whose_commit_answer_was_lost_names_the_token_that_may_be_live(
    monkeypatch: pytest.MonkeyPatch, _kept_copies: None
) -> None:
    stored: list[str] = []

    class _Stores(LostAnswers):
        async def execute(self, sql: str, *args: Any) -> str:
            stored.append(args[1])
            return await super().execute(sql, *args)

    class _Fails(LostAnswers):
        async def execute(self, sql: str, *args: Any) -> str:
            raise _Statement

    pooled(monkeypatch, _Stores())
    with pytest.raises(pg.PostgresUnavailableError) as lost:
        await org_scim_tokens.issue("acme")
    assert lost.value.extra["outcome_unknown"] is True
    assert [lost.value.extra["token_id"]] == stored and len(stored[0]) == 64
    # A statement that failed was rolled back: no token is stored, and the error names none.
    pooled(monkeypatch, _Fails())
    with pytest.raises(pg.PostgresUnavailableError) as failed:
        await org_scim_tokens.issue("acme")
    assert failed.value.extra["outcome_unknown"] is False and "token_id" not in failed.value.extra


@pytest.mark.parametrize(
    ("sqlstate", "constraint", "refusal"),
    [
        ("23505", "org_oidc_connections_org_issuer_key", "Taken: issuer"),
        ("23505", "org_oidc_connections_one_enabled", "Taken: enabled"),
        ("23514", "org_oidc_connections_admin_group", "NoAdminGroup: "),
    ],
)
async def test_a_connection_the_table_refuses_is_rolled_back_and_named_by_its_constraint(
    monkeypatch: pytest.MonkeyPatch,
    _kept_copies: None,
    sqlstate: str,
    constraint: str,
    refusal: str,
) -> None:
    """The driver's unique and check violations, through the transaction the write opens."""
    rolled_back: list[bool] = []

    class _Refuses(LostAnswers):
        async def fetchrow(self, sql: str, *args: Any) -> Any:
            raise asyncpg.PostgresError.new({"C": sqlstate, "M": "refused", "n": constraint})

        async def rollback(self) -> None:
            rolled_back.append(True)

    conn = _Refuses()
    pooled(monkeypatch, conn)
    with pytest.raises((org_connections.Taken, org_connections.NoAdminGroup)) as refused:
        await org_connections.write("acme", "", **_NEW_CONNECTION)
    assert f"{type(refused.value).__name__}: {refused.value}" == refusal
    assert rolled_back == [True] and conn.landed == []


# -- the census ----------------------------------------------------------------------------

# A row lock is no write. Loom's SQL keywords are capitals.
_LOCKS = re.compile(r"\bFOR (?:NO KEY )?(?:UPDATE|SHARE)\b")
_WRITES = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|MERGE|TRUNCATE|CREATE|ALTER|DROP)\b"
    r"|\b(?:setval|nextval|pg_notify|pg_logical_emit_message)\("
)
_NAMES_PG = re.compile(r"\bpg\b")
_Function = ast.FunctionDef | ast.AsyncFunctionDef


def _writes(texts: list[str]) -> bool:
    return bool(_WRITES.search(_LOCKS.sub("", " ".join(texts))))


def _module_name(path: str) -> str:
    return path.removesuffix(".py").replace("/", ".").removesuffix(".__init__")


def _dotted(node: ast.AST) -> str | None:
    """`a.b.c` for a name or the attributes of one, else None."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and (owner := _dotted(node.value)) is not None:
        return f"{owner}.{node.attr}"
    return None


class _Module:
    """One file: its constants, the names it imports from `server/`, its functions by name
    and qualified name, the function each node belongs to, its calls by callee, for each
    function the names it binds and the values it assigns them, and the values its
    classes and their methods assign an attribute."""

    def __init__(self, path: str, tree: ast.Module, by_name: dict[str, str]) -> None:
        self.path = path
        self.tree = tree
        self.by_name = by_name
        self.consts: dict[str, ast.AST] = {}
        self.imports: dict[str, tuple[str, str | None]] = {}
        self.functions: dict[str, list[_Function]] = {}
        self.qualified: dict[int, str] = {}
        self.owner: dict[int, _Function | None] = {}
        self.calls: dict[str, list[ast.Call]] = {}
        self.locals: dict[int, dict[str, list[ast.AST]]] = {}
        self.bound: dict[int, set[str]] = {}
        self.attrs: dict[str, list[ast.AST]] = {}
        for node in tree.body:
            if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    if isinstance(target, ast.Name):
                        self.consts[target.id] = node.value
        self._walk(tree, None, "")

    def _walk(self, node: ast.AST, fn: _Function | None, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            self.owner[id(child)] = fn
            if isinstance(child, ast.Import):
                for alias in child.names:
                    if alias.name in self.by_name:  # bound as `asname`, or named in full
                        source = self.by_name[alias.name]
                        self.imports[alias.asname or alias.name] = (source, None)
                continue
            if isinstance(child, ast.ImportFrom):
                for alias in child.names:
                    inner = f"{child.module}.{alias.name}"
                    if inner in self.by_name:  # a module
                        self.imports[alias.asname or alias.name] = (self.by_name[inner], None)
                    elif child.module in self.by_name:  # a name of a module
                        source = self.by_name[child.module]
                        self.imports[alias.asname or alias.name] = (source, alias.name)
                continue
            if isinstance(child, _Function):
                self.functions.setdefault(child.name, []).append(child)
                self.qualified[id(child)] = prefix + child.name
                self.locals[id(child)] = {}
                self.bound[id(child)] = set()
                self._walk(child, child, f"{prefix}{child.name}.")
                continue
            if fn is not None:
                if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                    self.bound[id(fn)].add(child.id)
                elif isinstance(child, ast.arg):  # a lambda's too
                    self.bound[id(fn)].add(child.arg)
                elif isinstance(child, ast.ExceptHandler) and child.name:
                    self.bound[id(fn)].add(child.name)
            if isinstance(child, ast.Call):
                callee = child.func
                name = callee.id if isinstance(callee, ast.Name) else getattr(callee, "attr", "")
                self.calls.setdefault(name, []).append(child)
            if isinstance(child, ast.Assign | ast.AnnAssign | ast.AugAssign | ast.NamedExpr):
                self._assigned(
                    child.targets if isinstance(child, ast.Assign) else [child.target],
                    child.value,
                    fn,
                    in_class=isinstance(node, ast.ClassDef),
                )
            elif isinstance(child, ast.For | ast.AsyncFor):
                self._assigned([child.target], child.iter, fn, in_class=False)
            inner = f"{prefix}{child.name}." if isinstance(child, ast.ClassDef) else prefix
            self._walk(child, fn, inner)

    def _assigned(
        self,
        targets: list[ast.expr],
        value: ast.AST | None,
        fn: _Function | None,
        *,
        in_class: bool,
    ) -> None:
        if value is None:
            return
        for target in (n for t in targets for n in ast.walk(t)):
            if isinstance(target, ast.Name) and in_class:
                self.attrs.setdefault(target.id, []).append(value)
            elif isinstance(target, ast.Name) and fn is not None:
                self.locals[id(fn)].setdefault(target.id, []).append(value)
            elif isinstance(target, ast.Attribute) and getattr(target.value, "id", "") == "self":
                self.attrs.setdefault(target.attr, []).append(value)

    def site(self, node: ast.AST) -> str:
        fn = self.owner[id(node)]
        return f"{self.path}::{self.qualified[id(fn)] if fn is not None else '<module>'}"


class _Census:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.paths = sorted(p.relative_to(root).as_posix() for p in (root / "server").rglob("*.py"))
        self.by_name = {_module_name(p): p for p in self.paths}
        self.modules: dict[str, _Module] = {}

    def module(self, path: str) -> _Module:
        if path not in self.modules:
            tree = ast.parse((self.root / path).read_text())
            self.modules[path] = _Module(path, tree, self.by_name)
        return self.modules[path]

    def texts(self, path: str, node: ast.AST, fn: _Function | None, seen: set[Any]) -> list[str]:
        """The string literals the expression can hold."""
        module = self.module(path)
        out: list[str] = []
        for n in ast.walk(node):
            if isinstance(n, ast.Constant) and isinstance(n.value, str):
                out.append(n.value)
            elif isinstance(n, ast.Name):
                out += self.named(path, n.id, fn, seen)
            elif isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name):
                source, name = module.imports.get(n.value.id, ("", ""))
                if name is None:
                    out += self.named(source, n.attr, None, seen)
                elif n.value.id in ("self", "cls") and (path, n.attr) not in seen:
                    seen.add((path, n.attr))
                    for value in module.attrs.get(n.attr, ()):
                        out += self.texts(path, value, module.owner[id(value)], seen)
        return out

    def named(self, path: str, name: str, fn: _Function | None, seen: set[Any]) -> list[str]:
        """What `name` can hold in `fn` of the module. A name that `fn` or a function
        around it binds: its assignments there and the arguments that function's callers
        pass for it. Any other: the module's constant, what the function of that name
        returns, or the imported name."""
        if not path:
            return []
        module = self.module(path)
        while fn is not None and name not in module.bound[id(fn)]:
            fn = module.owner[id(fn)]
        key = (path, id(fn), name)
        if key in seen:
            return []
        seen.add(key)
        out: list[str] = []
        if fn is not None:
            for value in module.locals[id(fn)].get(name, ()):
                out += self.texts(path, value, fn, seen)
            return out + self.passed(path, fn, name, seen)
        if name in module.consts:
            out += self.texts(path, module.consts[name], None, seen)
        for made in module.functions.get(name, ()):
            for n in ast.walk(made):
                if isinstance(n, ast.Return) and n.value is not None:
                    out += self.texts(path, n.value, module.owner[id(n)], seen)
        source, imported = module.imports.get(name, ("", None))
        if imported is not None:
            out += self.named(source, imported, None, seen)
        return out

    def passed(self, path: str, fn: _Function, name: str, seen: set[Any]) -> list[str]:
        """What the module's calls of `fn` pass for its parameter `name`."""
        module = self.module(path)
        params = [a.arg for a in (*fn.args.posonlyargs, *fn.args.args)]
        if name not in params and name not in [a.arg for a in fn.args.kwonlyargs]:
            return []
        out: list[str] = []
        for call in module.calls.get(fn.name, ()):
            bound = isinstance(call.func, ast.Attribute)
            # `conn.execute(...)` is no call of a function `execute` of the module.
            if bound and getattr(call.func.value, "id", "") not in ("self", "cls"):
                continue
            at = params.index(name) - bound if name in params else -1
            given = [call.args[at]] if 0 <= at < len(call.args) else []
            given += [k.value for k in call.keywords if k.arg == name]
            for value in given:
                out += self.texts(path, value, module.owner[id(call)], seen)
        return out

    def found(self) -> dict[str, set[str]]:
        """Each site with what the scan found there: `write`, a single statement that
        writes, and `unread`, one it cannot read."""
        out: dict[str, set[str]] = {}
        for path in self.paths:
            # A module that names `pg` in no way sends no statement through it.
            if path != PG and not _NAMES_PG.search((self.root / path).read_text()):
                continue
            module = self.module(path)
            helpers = {
                local: name
                for local, (source, name) in module.imports.items()
                if source == PG and name in (*SINGLE, "connection")
            }
            if path == PG:
                helpers = {name: name for name in (*SINGLE, "connection")}
            aliases = {
                a for a, (source, name) in module.imports.items() if (source, name) == (PG, None)
            }
            called: set[int] = set()
            unread: set[str] = set()
            for node in ast.walk(module.tree):
                if isinstance(node, ast.Call):
                    called.add(id(node.func))
                    helper = self._helper(node.func, helpers, aliases)
                    if helper == "connection":
                        unread.add(module.site(node))
                    elif helper is not None:
                        fn = module.owner[id(node)]
                        texts = self.texts(path, node.args[0], fn, set()) if node.args else []
                        if _writes(texts):
                            out.setdefault(module.site(node), set()).add("write")
                        # A statement the function is given: only this module's callers
                        # are read.
                        if not texts or self._given(module, node.args[0], fn):
                            unread.add(module.site(node))
                elif id(node) not in called and self._helper(node, helpers, aliases) in SINGLE:
                    if not isinstance(node, ast.Name) or isinstance(node.ctx, ast.Load):
                        unread.add(module.site(node))
            # The helpers of `pg` send their callers' statements, which their callers' sites
            # answer for.
            for site in unread if path != PG else ():
                out.setdefault(site, set()).add("unread")
        return out

    @staticmethod
    def _given(module: _Module, node: ast.AST, fn: _Function | None) -> bool:
        """Whether the statement is a parameter of the function that binds its name."""
        if not isinstance(node, ast.Name):
            return False
        while fn is not None and node.id not in module.bound[id(fn)]:
            fn = module.owner[id(fn)]
        if fn is None:
            return False
        args = fn.args
        return node.id in {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}

    @staticmethod
    def _helper(node: ast.AST, helpers: dict[str, str], aliases: set[str]) -> str | None:
        """The helper of `pg` the expression names: one imported by name, or `<helper>` of
        an expression that holds `pg`, as `pg.execute` and
        `(pg if conn is None else conn).execute` do."""
        if isinstance(node, ast.Name):
            return helpers.get(node.id)
        if (
            isinstance(node, ast.Attribute)
            and node.attr in (*SINGLE, "connection")
            and any(_dotted(n) in aliases for n in ast.walk(node.value))
        ):
            return node.attr
        return None


def test_every_single_statement_write_is_listed() -> None:
    """The one scan of the tree in this file: the sites it finds are those listed, and none
    listed as reads sends a statement the scan reads as a write."""
    found = _Census(ROOT).found()
    new, gone = sorted(set(found) - set(SITES)), sorted(set(SITES) - set(found))
    assert not new, (
        f"{new} send a statement outside a transaction that writes, or that the census cannot "
        "read. Write what a failover must not lose in pg.transaction() or through "
        "pg.execute_in_transaction; list anything else in SITES with its kind."
    )
    assert not gone, f"{gone} send no such statement any more: delete their SITES entries"
    writes = sorted(
        site
        for site, entry in SITES.items()
        if entry.startswith("reads: ") and found[site] != {"unread"}
    )
    assert not writes, f"{writes} are listed as reads and send a statement that writes"


def test_each_entry_says_what_it_writes() -> None:
    for site, entry in SITES.items():
        kind, _, detail = entry.partition(": ")
        assert kind in (*LOSABLE, "durable", "reads"), (site, entry)
        assert detail or kind in LOSABLE, (site, entry)


def test_no_durable_write_joins_those_sent_alone() -> None:
    durable = [site for site, entry in SITES.items() if entry.startswith("durable: ")]
    assert len(durable) == DURABLE_SENT_ALONE, (
        "a durable write is sent in pg.transaction() or through pg.execute_in_transaction; "
        "lower DURABLE_SENT_ALONE when one moves there"
    )


def test_every_statement_helper_of_pg_is_one_the_census_knows() -> None:
    """A helper of `pg` that takes a statement is scanned, or sends it in a transaction."""
    tree = ast.parse((ROOT / PG).read_text())
    takes_sql = {
        node.name
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and [a.arg for a in node.args.args][:1] == ["sql"]
    }
    assert takes_sql == {*SINGLE, *IN_TRANSACTION}


_SCANNED = """
import server.core.pg
import server.core.pg as store
from server.core import pg
from server.core.pg import fetchval
from server.store.statements import PUT, bump

_READ = "SELECT a FROM t WHERE a = $1 FOR UPDATE"
_DROP = f"DELETE FROM t WHERE {_READ}"


async def reads(a):
    return await pg.fetch(_READ, a)


async def constant(a):
    await pg.execute(_DROP, a)


async def imported(a):
    await pg.fetchrow(PUT, a)


async def local(a):
    sql = "UPDATE t SET a = $1"
    sql += " RETURNING a"
    return await fetchval(sql, a)


async def built(a):
    await pg.fetchval(bump("t"), a)


async def _run(statement, a):
    await pg.execute(statement, a)


async def given(a):
    await _run("INSERT INTO t VALUES ($1)", a)


async def _fetch(statement, a):
    return await pg.fetch(statement, a)


async def gives_a_read(a):
    return await _fetch(_READ, a)


async def handed_on(conn, a):
    run = pg.fetch if conn is None else conn.fetch
    return await run(_READ, a)


async def either(conn, a):
    await (pg if conn is None else conn).execute(_DROP, a)


async def either_reads(conn, a):
    return await (pg if conn is None else conn).fetch(_READ, a)


async def renamed(a):
    await store.execute(_DROP, a)


async def in_full(a):
    await server.core.pg.execute(_DROP, a)


async def table():
    await pg.execute("CREATE TABLE IF NOT EXISTS t (a int)")


async def unread(conn, a):
    async with pg.connection() as held:
        await held.execute(conn.sql, a)


async def each(a):
    for sql in (_READ, _DROP):
        await pg.execute(sql, a)


class Store:
    _BUMP = "UPDATE t SET n = n + 1"

    def __init__(self, table):
        self.read_sql = f"SELECT a FROM {table}"

    async def notify(self, a):
        await pg.execute("SELECT pg_notify($1, 'n')", a)

    async def bump(self, a):
        await pg.execute(self._BUMP, a)

    async def read(self, a):
        return await pg.fetch(self.read_sql, a)

    async def kept(self, a):
        await pg.execute_in_transaction(_DROP, a)
        async with pg.transaction() as conn:
            await conn.execute(_DROP, a)
"""
_STATEMENTS = """
PUT = "INSERT INTO t VALUES ($1) ON CONFLICT (a) DO UPDATE SET a = EXCLUDED.a"


def bump(table):
    return f"UPDATE {table} SET n = n + 1 WHERE a = $1"
"""


def test_the_census_reads_a_statement_through_each_way_it_is_named(tmp_path: Path) -> None:
    for name, text in {
        "core/pg.py": "",
        "store/sites.py": _SCANNED,
        "store/statements.py": _STATEMENTS,
    }.items():
        file = tmp_path / "server" / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    found = {
        site.removeprefix("server/store/sites.py::"): kinds
        for site, kinds in _Census(tmp_path).found().items()
    }
    assert found == {
        "constant": {"write"},
        "imported": {"write"},
        "local": {"write"},
        "built": {"write"},
        # A statement the function is given is unread whatever this module's callers pass:
        # another module's caller is not read.
        "_run": {"write", "unread"},
        "_fetch": {"unread"},
        "handed_on": {"unread"},
        "either": {"write"},
        "renamed": {"write"},
        "in_full": {"write"},
        "table": {"write"},
        "unread": {"unread"},
        "each": {"write"},
        "Store.notify": {"write"},
        "Store.bump": {"write"},
    }
