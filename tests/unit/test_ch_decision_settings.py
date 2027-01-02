"""Decision statements run with the query condition cache off (`server/core/ch.py`).

A statement whose answer decides access, erasure or existence sends
`use_query_condition_cache = 0`, through `ch.decision_settings()` or inside a
`ch.decision_reads()` block. A defect these fail on: a decision funnel that sends a
statement outside the block, a caller's own value that turns the cache back on inside it,
a task spawned in the block that loses it, and the block tied to sequential reads, which
would take the cache from the mirror candidate stream too. A new decision statement adds
its funnel to `FUNNELS`; the provisioning census, which needs the attach fixtures, has its
case in `tests/unit/test_cell_scim_precondition.py`, and the registry reads have their
cases below: those of whether a namespace is a repository's, which the unit fixtures stand
in for, and `REGISTRY_READS`, the repository registry's and the tracker registry's read of
a binding's store, each with the consistency it is sent at.
One function sends every ClickHouse statement of the erasure's held steps
(`server/erasure/store/steps_held.py`), which a case below checks by the module's source.
The legal hold store's reads that a deleting path asks have one funnel, which calls the
functions this file imported before the unit suite's stand-ins replace them, and the check
under a tombstone write has its own. The statements a purge or a hold release picks its
rows by, which read the legal holds in their own text, have one funnel each, and so has
the head read of a document purge's hold check. The statements a hold update or release
counts what it lets run by have one funnel each. The reads a hold release judges a group
of free records by have four funnels.
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import json
import math
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final
from unittest.mock import AsyncMock

import numpy as np
import pytest
from fastapi import HTTPException

from server.assistant.store import feedback as feedback_store
from server.auth import (
    agents,
    alias_rows,
    aliases,
    authz,
    ceiling_access,
    consent,
    identity_index,
    jit,
    local_orgs,
    machines,
    namespace_labels,
    namespace_rows,
    org_claims,
    personal_namespace,
    reader_identity,
    revocation,
    scim,
    scim_people,
    self_signup,
    subject_revocation,
)
from server.auth.alias_rows import AliasClaim

# Imported before the unit suite's stand-ins replace the module's function for every gate
# check and its reads of an org's removal entries and label sets for every test
# (`_no_label_state`).
from server.auth.namespace_labels import _load as load_label_settings
from server.auth.namespace_labels import _load_any_set, _load_removals
from server.auth.reader_identity import ReaderIdentity
from server.cli import authority_switch, doctor_rollback, instance_export, journal_widening
from server.cli.journal_replay import Opened
from server.code.api.models_repos import CodeRepoAddBranchInput
from server.code.app import person_rows, repo_admin
from server.code.app.index import mirrors, orphans, repo_registry, retire
from server.code.app.index import registry as code_registry
from server.code.store.index import CodeRepo, code_repo_audience, preview_parts, preview_rows
from server.core import (
    absorbs_here,
    backup_points,
    ch,
    control_state,
    governance_replay,
    grant_cache,
    idempotency,
    label_scope,
    lease_writes,
    org_admins,
    per_item_scope,
    pg,
    public_grants,
    unconfirmed,
)
from server.core.ch_params import chunks
from server.core.datetimes import naive_utc_now
from server.core.errors import AuthInsufficientError
from server.core.label_scope import LABEL_READER_MIGRATION, LabelScope
from server.core.label_scope import ItemRef as LabelItem
from server.core.naming import shadow_of
from server.core.store import governance_outbox
from server.core.vectors.index import access_sets as mirror_ranges
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index import vector_centroids
from server.core.vectors.index.classes import CLASS_INDEXES
from server.erasure.app import (
    label_reach,
    org_delete,
    saga_steps,
    speaker_added,
    speaker_derived,
    speaker_entries,
    speaker_outside,
    speaker_preview,
    speaker_saga,
)
from server.erasure.domain.held_scope import HeldScope, include
from server.erasure.domain.scopes import SpeakerScope, parse_speaker_scope
from server.erasure.domain.speaker_match import HashedPerson, runs_record
from server.erasure.store import (
    census,
    derived_rows,
    hold_waits,
    ledger,
    org_scope,
    outside_rows,
    removal_markers,
    scope_reads,
    speaker_code_rows,
    speaker_items,
    speaker_suppressions,
    steps_held,
    steps_index_vectors,
    steps_knowledge_sources,
    steps_ledgers,
    steps_living_documents,
    steps_memory,
    steps_pg,
    steps_principals,
    steps_proven,
)
from server.erasure.store import refusals as refusal_steps
from server.erasure.store.org_deletions import Deletion
from server.erasure.store.predicates import CONSENT_PERSON
from server.erasure.store.speaker_items import (
    PREVIEW_ADDED,
    PREVIEW_DERIVED,
    PREVIEW_DOC,
    PREVIEW_NAMESPACE,
    PREVIEW_ROWS,
    PREVIEW_RUNS,
    Item,
    decision_item,
    dumps,
    key_text,
)
from server.erasure.store.steps_held import ReleaseKeys
from server.identity.app import (
    direct_roles,
    namespace_classification,
    namespace_kinds,
    public_grant,
)
from server.identity.domain import relations
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.identity.domain.relations import RelationDef
from server.identity.store import grants as grants_store
from server.identity.store import instance_transfers, namespace_census, public_previews
from server.identity.store import namespaces as namespaces_repo
from server.insights.store import sql_access as sql_access_store
from server.knowledge.api.models_access_explain import KnowledgeAccessExplainInput
from server.knowledge.api.models_findings import KnowledgeLinksConfirmInput
from server.knowledge.api.models_source_locate import KnowledgeSourceLocateInput
from server.knowledge.api.models_sources import KnowledgeSourceWorkerAssignInput
from server.knowledge.app import (
    access_explain,
    assigned_sources,
    audience_admission,
    copy_freshness,
    decision_strata,
    document_state,
    findings,
    hold_release,
    item_check,
    item_links_read,
    item_links_write,
    recording_summaries,
    restore_reconcile,
    revocation_purge,
    rolling_sweep,
    source_access,
    source_locate,
    source_search,
    source_windows,
    source_worker_turns,
    vector_ivf_maintenance,
)
from server.knowledge.app import document_removals as removals_app
from server.knowledge.app import legal_holds as legal_holds_app
from server.knowledge.app import sources as source_ops
from server.knowledge.app import writes as knowledge_writes
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.app.source_governance import PassReads
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.addresses import decision_address
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.audience_admission import Binding, Enrolment
from server.knowledge.domain.discussion import Turn, section_map
from server.knowledge.domain.item_links import ItemRef, Writer
from server.knowledge.domain.legal_holds import EMPTY, HeldSet, held_params
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.source_controls import Controls
from server.knowledge.domain.sources import MIRRORED_ACCESS, GroupEvidence, KnowledgeSource
from server.knowledge.domain.speaker_text import PLACEHOLDER
from server.knowledge.domain.vector_copy import CopyRows
from server.knowledge.store import (
    access_sets,
    archive_imports,
    catalog,
    discussion_turns,
    document_facets,
    document_label_heads,
    document_marks,
    document_parses,
    document_purge,
    document_removals,
    documents,
    entity_catalog_state,
    erasure_hold,
    held_items,
    ingestions,
    item_links,
    legal_holds,
    link_checks,
    person_addresses,
    retired_purge,
    revocation_queue,
    source_controls,
    source_governance,
    source_retirements,
    speaker_matches,
    transcribed_audio,
    vector_copy,
    vector_recentre,
)
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import chunks as chunk_store
from server.knowledge.store import composites as composite_store
from server.knowledge.store import content_restores as content_restore_store
from server.knowledge.store import decision_strata as decision_strata_store
from server.knowledge.store import facet_query as facet_query_store
from server.knowledge.store import field_classes as field_class_store
from server.knowledge.store import group_members as identity_groups
from server.knowledge.store import mirrors as knowledge_mirrors
from server.knowledge.store import org_identity as org_identity_store
from server.knowledge.store import presenters as presenter_store
from server.knowledge.store import rolling as rolling_store
from server.knowledge.store import screen_terms as screen_terms_store
from server.knowledge.store import source_access as knowledge_access_store
from server.knowledge.store import sources as source_store
from server.knowledge.store.ingestions import Lane

# Imported before the unit suite's stand-in replaces the module's function for every read
# of a namespace's active holds, of the erasures waiting at an address and of the erasures
# a hold change lets finish (`_no_legal_holds`).
from server.knowledge.store.legal_holds import active_count as _active_count
from server.knowledge.store.legal_holds import active_namespaces as _active_namespaces
from server.knowledge.store.legal_holds import active_rows as _active_rows
from server.knowledge.store.legal_holds import waiting_erasure_of as _waiting_erasure_of
from server.knowledge.store.legal_holds import would_run_erasures as _would_run_erasures

# Imported before the unit suite's stand-ins replace the module's functions for every
# source removal and profile apply (`audit_retirements`).
from server.knowledge.store.link_audits import retire_sources as retire_audit_sources
from server.knowledge.store.link_audits import retire_versions as retire_audit_versions

# Imported before the unit suite's stand-in replaces the module's function for every read
# of copy stamps (`_no_assigned_sources`).
from server.knowledge.store.source_retirements import switched_in
from server.live.domain import reduce as live_reduce
from server.live.store import handles as live_handles
from server.live.store import sources as live_sources
from server.live.store import specs as live_specs
from server.memory.api.models_lifecycle import MemoryEvidenceInput
from server.memory.api.models_records import (
    MemoryRecordConflictsInput,
    MemoryRecordQueryInput,
    MemoryRecordWriteInput,
    RecordFieldInput,
)
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.api.models_unreadable import MemoryDeleteUnreadableInput
from server.memory.app import (
    blacklist_guard,
    copy_ops,
    curation,
    decision_cascade_acts,
    decision_current,
    decision_ends,
    decision_gates,
    decision_lineage,
    decision_lineage_links,
    decision_lineage_write,
    decision_mirror,
    decision_moves,
    decision_narrowing,
    decision_orphans,
    decision_people_read,
    decision_purge,
    decision_residue,
    decision_review_rights,
    decision_sample,
    decision_versions_read,
    declassify,
    deep_evidence,
    derived_erasure,
    entity_person_erasure,
    evidence_reads,
    items_gone,
    labels,
    link_ends,
    namespace_rollback,
    person_identity,
    projection_failures,
    records,
    run_reads,
    sensitivity_sweep,
    snapshot_rows,
    speaker_decisions,
)
from server.memory.app import evidence as memory_evidence
from server.memory.app.search import evidence_support
from server.memory.app.search import payload as search_payload
from server.memory.domain import refusals as refusal_domain
from server.memory.domain.decision_scope import scope_of
from server.memory.domain.decision_split import Part, SplitPlan
from server.memory.domain.lineage import AUTHOR_UNREAD, EXTRACTOR_WRITER, LineageEdge
from server.memory.domain.past_time import list_served_statuses
from server.memory.domain.rollback import RollbackAction, RollbackPlan
from server.memory.domain.search_types import RowKey
from server.memory.store import (
    Identity,
    MemoryRow,
    WriterKey,
    apart_turns,
    conflict_resolver,
    conflicts,
    decision_sources,
    entity_records,
    hidden_keys,
    high_identity_keys,
    history,
    holds_high_head,
    keys_held_in_scope,
    label_heads_by_identity_keys,
    label_heads_by_keys,
    label_item_sets,
    label_rows_by_keys,
    label_sets,
    memory_shadows_holding_other_sets,
    publication_requests,
    read_chunks,
    read_entity_summaries,
    record_query,
    refusals,
    review_gate,
    rows_read,
    shadow_holds_other_sets,
    withheld_writer_keys,
    without_chunks_under_high,
)
from server.memory.store import blacklist as blacklist_store
from server.memory.store import change_requests as change_request_store
from server.memory.store import code_links as code_link_store
from server.memory.store import decision_purge as decision_purge_store
from server.memory.store import declassify as declassify_store
from server.memory.store import past_time as past_time_store
from server.memory.store import shared as shared_repo
from server.memory.store.records import KindRecord
from server.observability import invocation
from server.tasks.store import repo as task_repo
from server.tracker.app import github_feed as tracker_feed
from server.tracker.app import loom_gate
from server.tracker.app import registry_sources as tracker_registry
from server.tracker.domain.scope import ReadScope
from tests.unit import speaker_world as sw
from tests.unit.principals import acting_as, principal

OFF = {"use_query_condition_cache": 0}
# Kept before the unit suite's stand-in replaces it for every read of withheld sources.
_WITHHOLDING_CARDS = catalog_store.withholding_cards


def test_decision_settings_is_a_new_dict_on_every_call() -> None:
    first = ch.decision_settings()
    first["max_threads"] = 1
    assert ch.decision_settings() == OFF


def test_inside_the_block_a_statement_sends_the_cache_off_over_the_callers_value() -> None:
    sql = "SELECT 1"
    asked = {"use_query_condition_cache": 1, "max_threads": 2}
    with ch.decision_reads():
        sent = ch.statement_settings(sql, asked)
    assert sent["use_query_condition_cache"] == 0 and sent["max_threads"] == 2
    assert asked["use_query_condition_cache"] == 1  # the caller's dict is left as it was


def test_outside_the_block_nothing_is_added() -> None:
    assert "use_query_condition_cache" not in ch.statement_settings("SELECT 1")
    with ch.decision_reads():
        pass
    assert not ch.decision_reads_var.get()


async def test_a_task_spawned_inside_the_block_inherits_it() -> None:
    async def settings_of_a_statement() -> dict[str, Any]:
        await asyncio.sleep(0)
        return ch.statement_settings("SELECT 1")

    with ch.decision_reads():
        task = asyncio.create_task(settings_of_a_statement())
    assert (await task)["use_query_condition_cache"] == 0
    assert "use_query_condition_cache" not in await asyncio.create_task(settings_of_a_statement())


class _Counts(dict[str, Any]):
    """A read row in which every count reads 0."""

    def __missing__(self, key: str) -> int:
        return 0


# The start of the membership statement, which the recorder keeps of each statement.
_MEMBERSHIPS = "deleted, arrayExists(m -> lowerUTF8(trimBoth(m))"


class _SettingsRecorder:
    """A client that answers every read with no rows (a count row of zeros) and records
    the settings `CHClient` would send with each statement."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def _record(self, sql: str, settings: dict[str, Any] | None) -> None:
        self.sent.append((" ".join(sql.split())[:120], ch.statement_settings(sql, settings)))

    async def query_all(
        self, sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        self._record(sql, settings)
        return []

    async def query_one(
        self, sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> dict[str, Any]:
        self._record(sql, settings)
        return _Counts()

    async def execute(
        self, sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> int:
        self._record(sql, settings)
        return 0

    async def insert(self, table: str, rows: Any, **_: Any) -> None:
        """A write is no decision statement: not recorded."""

    @asynccontextmanager
    async def raw_stream(
        self, sql: str, params: Any = None, *, settings: dict[str, Any] | None = None
    ) -> AsyncIterator[AsyncIterator[bytes]]:
        self._record(sql, settings)

        async def body() -> AsyncIterator[bytes]:
            for chunk in ():
                yield chunk

        yield body()


@asynccontextmanager
async def _reads_answer(
    client: _SettingsRecorder, *answers: list[dict[str, Any]]
) -> AsyncIterator[None]:
    """`client`, whose first `query_all` calls answer `answers` in order and every later
    one none, so a funnel that reads keys or places first sends the statements they
    lead to."""
    left = list(reversed(answers))

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        await _SettingsRecorder.query_all(client, sql, params, settings)
        return left.pop() if left else []

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        yield


async def _label_heads_released_deleted(client: _SettingsRecorder) -> None:
    """The delete of the label heads a release left, whose read finds one key left: the
    delete's own count follows it."""
    async with _reads_answer(client, [{"k": 1}]):
        await steps_memory.delete_label_heads_left_at(
            "acme",
            "docs",
            ["kb://acme/notes.md"],
            ch=client,  # type: ignore[arg-type]
        )


async def _label_heads_fill(client: _SettingsRecorder) -> None:
    """The fill, whose read of the places finds a small namespace and one past the batch
    bound: one copy of the small namespace, one of the large one's month, the marker."""
    large = document_label_heads.FILL_BATCH_ROWS + 1
    places = [
        {"org": "acme", "namespace": "docs", "month": 202601, "n": 1},
        {"org": "acme", "namespace": "wiki", "month": 202601, "n": large},
    ]
    async with _reads_answer(client, places):
        await document_label_heads.fill(client, progress=lambda _: None)  # type: ignore[arg-type]


# The census of the saga whose label heads re-verify counts and deletes.
_HEADS_CENSUS = datetime(2026, 12, 3, 9, 30)


async def _label_heads_left_paged(client: _SettingsRecorder) -> None:
    """The delete of the label heads an erasure left past the rows that stay one delete
    binds: its read of those rows finds more of them, its page read one key left, and
    the delete's own count follows it."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(steps_memory, "LABEL_HEADS_KEPT_MAX", 0)
        async with _reads_answer(client, [{"k": 1}], [{"k": 2}]):
            await steps_memory.delete_label_heads_left(
                "acme",
                "namespace",
                ["docs"],
                before=_HEADS_CENSUS,
                ch=client,  # type: ignore[arg-type]
            )


async def _access_sets_count(client: _SettingsRecorder) -> None:
    """A turn's count of a mirror's access sets, whose read answers its one row: an
    aggregate with no GROUP BY, here one that calls for no write."""
    nothing = {"changed": 0, "counted": 1, "unstamped": 0, "unlisted": 0, "cut": 0, "orphans": []}
    nothing |= {"zero_rows": 0, "zero_total": 0, "copy_rows": 0}

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        await _SettingsRecorder.query_all(client, sql, params, settings)
        return [nothing]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        await access_sets.refresh("acme", "acl-0123456789abcdef01234567", model="m1", ch=client)  # type: ignore[arg-type]


async def _revocation_past_the_spellings_read(client: _SettingsRecorder) -> None:
    """A subject revocation whose subject more pairs of handle and address name than the
    spellings read takes: that read, the read of the verified pairs and the read of the
    stored handles that are the subject in another case. What it records is stood in."""
    pairs = [
        {"owner_email": f"u-{i:04}", "contact_email": "ada@example.com"}
        for i in range(aliases.WHOLE_TIE_ROWS + 1)
    ]

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        await _SettingsRecorder.query_all(client, sql, params, settings)
        return pairs if "contact_email" in sql else [{"owner_email": "Ada@Example.com"}]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        patch.setattr(subject_revocation, "record", AsyncMock(return_value=({}, False)))
        patch.setattr(subject_revocation, "finish", AsyncMock())
        with pytest.raises(aliases.TooManySpellings) as over:
            await subject_revocation.revoke_in_org("acme", "Ada@example.com", by="admin:ops")
    assert over.value.revoked == ("Ada@example.com", "ada@example.com", "Ada@Example.com")
    handle_reads = [sql for sql, _ in client.sent if "contact_email" not in sql]
    assert len(client.sent) == 3 and len(handle_reads) == 1, client.sent


async def _label_sets_read() -> None:
    """The loader's read of a shadow's label sets, past this process's copy."""
    namespace_labels._shadow_sets.clear()
    await namespace_labels.shadow_sets("acme", ["c~derived"])


async def _through(module: Any, read: Awaitable[Any], client: _SettingsRecorder) -> None:
    """`read`, with `module`'s own binding of `get_client` answering `client`."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(module, "get_client", lambda: client)
        await read


async def _held_name(client: _SettingsRecorder) -> None:
    """A claim's read of what holds a name, its live org admin branch included. The
    recorder's row holds the name, so the claim is refused."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(org_admins, "local", lambda: True)
        with pytest.raises(HTTPException):
            await self_signup.refuse_empowered(client, "acme", "team")


async def _rollback_check(client: _SettingsRecorder) -> None:
    """`loom doctor --rollback-to` below the reader release: its reads of the bot writers,
    the registered bots and the labelled state, which decide whether a rollback is safe.
    The doctor sends each over HTTP with `ch.query_settings()`."""

    def query(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        client.sent.append((" ".join(sql.split())[:120], ch.query_settings()))
        return [_Counts()]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pg, "enabled", lambda: False)
        doctor_rollback.rollback_checks(LABEL_READER_MIGRATION - 1, query=query)


async def _mirror_documents_after_restore(client: _SettingsRecorder) -> None:
    """The reconcile's read, after a Postgres restore, of a document under a mirror's name
    once the registry names none: its answer sets the latch."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("server.core.pg.enabled", lambda: True)
        patch.setattr(knowledge_mirrors.pg_knowledge_mirrors, "any_live", _no_registered_mirror)
        assert await knowledge_mirrors.any_live(ch=client) is True  # type: ignore[arg-type]
    assert [sql[:40] for sql, _ in client.sent] == ["SELECT 1 AS live FROM loom.documents WHE"]


async def _no_registered_mirror() -> bool:
    return False


async def _mirror_check(client: _SettingsRecorder) -> None:
    """The plan's permission check: the statements of one checked batch."""

    async def check(self: ReadPlan, candidates: list[Any], *, chunks: bool = False) -> list[Any]:
        await ch.get_client().query_all("SELECT doc FROM loom.documents FINAL")
        return []

    plan = ReadPlan("acme", sources={("acl-mirror", "s1"): "docs"})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ReadPlan, "_check", check)
        await plan.check([{"chunk_idx": 0}])
    assert not plan.failed


async def _mirror_confirm(client: _SettingsRecorder) -> None:
    """The plan's read of the rows of the copies past their source's recheck age, which
    decides the copies a recheck asks about: a wrong read serves one."""
    key = ("acl-mirror", "11111111-2222-4333-8444-555555555555")
    plan = ReadPlan(
        "acme",
        sources={key: "docs"},
        listing_starts={key: datetime(2026, 1, 1, tzinfo=UTC)},
        recheck_ages={key: source_access.RecheckAge(60, "gdrive")},
    )
    document = {
        "namespace": key[0],
        "source_uri": f"gdrive:f1#{key[1]}",
        "tags": [f"source-id:{key[1]}"],
    }
    copy = source_access.Admitted("docs", dict(document), document)
    # No row comes back: the copy is withheld.
    assert await plan.confirm([copy]) == []
    assert not plan.failed
    # The rows' read (`documents.page_documents`), whose table the record cuts off.
    assert [sql[:48] for sql, _ in client.sent] == [
        "SELECT namespace, source_uri, title, source_link"
    ]


async def _mirror_admission(client: _SettingsRecorder) -> None:
    """The plan's admission of a mirrored source's access sets, which decides the counts a
    catalogue reader sees: the source's scope read again and the reader's groups read
    fresh."""
    real_scope = ReadPlan._refresh_scope

    async def refresh_scope(self: ReadPlan) -> None:
        bound, reader = self.sources, self.reader
        await real_scope(self)  # no row comes back: the binding is kept as it was
        self.sources, self.reader = bound, reader

    plan = ReadPlan(
        "acme",
        sources={("acl-mirror", "s1"): "docs"},
        reader=ReaderIdentity("ada", frozenset({"ada@example.com"}), frozenset()),
    )
    team = to_json(AccessList(groups=("eng@example.com",)))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ReadPlan, "_refresh_scope", refresh_scope)
        assert await plan.admits([("acl-mirror", "s1", team)]) == frozenset()
    assert not plan.failed
    assert any(_MEMBERSHIPS in sql for sql, _ in client.sent)


async def _fresh_access_check(client: _SettingsRecorder) -> None:
    """A fresh read's check of a mirrored item's current list: the reader's verified
    identity, the list's canonical owner and the source's group evidence."""
    record = client.query_all
    contact = {
        "namespace": "ada",
        "owner_email": "ada",
        "contact_email": "ada@example.com",
        "password_hash": "",
        "hosted_domain": "",
        "issuer": "",
    }

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        rows = await record(sql, params, settings, **kw)
        # The reader's verified contact row (`resolve_reader`), so the group evidence is
        # read too.
        return [contact] if "s.hosted_domain" in sql else rows

    access = AccessList(owner="bob@example.com", groups=("eng@example.com",))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        admitted = await source_access.current_access_admits(
            "acme", "acl-mirror", "s1", access, reader="ada", bound_s=3600
        )
    assert not admitted
    assert any(_MEMBERSHIPS in sql for sql, _ in client.sent)


async def _access_explanation(client: _SettingsRecorder) -> None:
    """An admin's explanation of why a person can or cannot read an item: the registry,
    the namespace's mirror, the copy, the person's verified identity, grant and org admin
    row, the source's listing and its group evidence."""
    record = client.query_all
    mirror = "acl-" + "1" * 24
    answers = {
        "FROM loom.knowledge_sources": {
            "namespace": "docs",
            "name": "notes",
            "credential_mode": "shared",
            "source_id": "s1",
            "owner_subject": "",
            "worker_subject": "",
        },
        "FROM loom.knowledge_mirrors": {"mirror": mirror, "namespace": "docs"},
        "FROM loom.documents": {
            "namespace": mirror,
            "source_uri": "kb://acme/notes.md#s1",
            "superseded_at": None,
            "access_json": to_json(AccessList(groups=("eng@example.com",))),
        },
        "s.hosted_domain": {
            "namespace": "ada",
            "owner_email": "ada",
            "contact_email": "ada@example.com",
            "password_hash": "",
            "hosted_domain": "",
            "issuer": "",
        },
    }

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        rows = await record(sql, params, settings, **kw)
        return [row for marker, row in answers.items() if marker in sql] or rows

    body = KnowledgeAccessExplainInput(
        org="acme", namespace="docs", item="kb://acme/notes.md", principal="ada"
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        patch.setattr("server.core.org_admins.get_client", lambda: client)
        await access_explain.handle_knowledge_access_explain(body)
    assert any(_MEMBERSHIPS in sql for sql, _ in client.sent)
    assert any("loom.org_admins" in sql for sql, _ in client.sent)


# A turn a capture stored apart that a label erasure's step finds in a derived shadow, which
# a taken memory's live link names, and the raw-turn chunk that copies it: the turn's delete
# reads the failed links held for retry, the memories a key the step leaves holds too, the
# memory the one held names, neither of which stays, the chunks and the counts of both
# deletes.
_TURN = "00000000-0000-4000-8000-000000000002"
_HELD_MEMORY = "00000000-0000-4000-8000-000000000003"
_LINKED_MEMORY = "00000000-0000-4000-8000-000000000004"
_TURN_ANSWERS: Final = {
    "l.ids AS ids": [
        {
            "eid": _TURN,
            "session_id": "s1",
            "user_id": "p1",
            "ids": [("team~derived", _LINKED_MEMORY)],
        }
    ],
    "FROM loom.memory_projection_failures": [
        {
            "eid": _TURN,
            "projection": "memory_belief_sources_apart",
            "ids": [_HELD_MEMORY],
            "links": "",
        }
    ],
    "toString(memory_id) AS id FROM": [],
    "toString(c.evidence_id) AS eid": [
        {
            "session_id": "s1",
            "chunk_index": 0,
            "sha": "a" * 64,
            "eid": _TURN,
            "agent": "a",
            "user_id": "p1",
        }
    ],
}


def _took_the_turn(client: _SettingsRecorder, read: list[str]) -> None:
    """The funnel read the held links, the memories a key the step leaves holds too, the
    memory the held links name and the chunks of the turn, and counted both."""
    assert any("FROM loom.memory_projection_failures" in sql for sql in read)
    stays = [sql for sql in read if "toString(memory_id) AS id FROM" in sql]
    assert any("{ids:Array(UUID)}" in sql for sql in stays)
    assert any("{ids:Array(UUID)}" not in sql for sql in stays)
    assert any("toString(c.evidence_id) AS eid" in sql for sql in read)
    for table in ("loom.memory_chunks", "loom.memory_evidence"):
        assert any(sql.startswith(f"SELECT count() AS n FROM {table} ") for sql, _ in client.sent)


async def _label_reached_step(client: _SettingsRecorder) -> None:
    """A namespace erasure's step over one derived shadow a label of the erased name
    reaches: the turns a capture stored apart that it takes, the failed links held for
    retry and the chunks that copy them, the keys it takes whole, the counts of its
    deletes, its documents, the rows its plan leaves, then the shadow's episodes no version
    left carries the label of, the holds on their addresses and the counts of their
    deletes."""
    from server.erasure.store.mutations import recorded_scope

    async def reached(org: str, names: Any, *, before: int) -> dict[str, labels.Reached]:
        return {"team~derived": labels.Reached((), ("ops#5:everyone",))}

    mark = "00000000-0000-4000-8000-000000000001"
    answers = {
        "AS mark FROM loom.document_marks": [{"source_uri": "a.md", "cause": "code", "mark": mark}],
        **_TURN_ANSWERS,
    }
    read: list[str] = []
    row = {"detail": json.dumps({"label_reach": {"team~derived": [0]}})}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        patch.setattr(labels, "label_reached_rows", reached)
        patch.setattr(label_reach.pg, "enabled", lambda: False)
        with label_reach.request_scope(row), recorded_scope(datetime(2026, 1, 1, tzinfo=UTC)):
            await label_reach.erase_label_reached("acme", "ops")
    assert any("loom.documents" in sql for sql in read)
    assert any("FROM loom.document_open_marks" in sql for sql, _ in client.sent)
    _took_the_turn(client, read)


async def _label_reached_residue(client: _SettingsRecorder) -> None:
    """A namespace erasure's census of what its step left in one derived shadow a label of
    the erased name reaches: the rows of each table the step erases from, the turns a
    capture stored apart that the reached rows still name, with the failed links held for
    retry and the chunks that copy them, and the reached documents and the holds on their
    addresses."""
    from server.erasure.store.mutations import recorded_scope

    async def reached(org: str, names: Any, *, before: int) -> dict[str, labels.Reached]:
        return {"team~derived": labels.Reached((), ("ops#5:everyone",))}

    read: list[str] = []
    row: Any = {"detail": json.dumps({"label_reach": {"team~derived": [0]}})}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, _TURN_ANSWERS, read))
        patch.setattr(labels, "label_reached_rows", reached)
        patch.setattr(label_reach.pg, "enabled", lambda: False)
        with recorded_scope(datetime(2026, 1, 1, tzinfo=UTC)):
            await label_reach.residue("acme", "ops", row)
    assert any("AS t, count() AS n FROM loom." in sql for sql, _ in client.sent)
    _took_the_turn(client, read)


async def _link_check(client: _SettingsRecorder) -> None:
    """An admin's check of where a link and an address stand: the namespace's sources, their
    sync states and mirror, the documents that store the link, the heads at the address,
    the keep-out entries that hold it and the exclusion lists. The namespace has no
    mirror, so no copy stream runs."""
    body = KnowledgeSourceLocateInput(
        org="acme", namespace="docs", entries=["https://example.com/page", "notion:page"]
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("server.knowledge.store.source_documents.get_client", lambda: client)
        await source_locate.handle_knowledge_source_locate(body)
    assert any("AS whole_hits" in sql for sql, _ in client.sent)
    assert any("DISTINCT source_uri, source_link" in sql for sql, _ in client.sent)


async def _user_search_traces(client: _SettingsRecorder) -> None:
    """A zero count skips the deletion of the user's search traces."""
    assert await steps_ledgers.delete_search_trace_log_by_user("acme", ["ada"]) == 0
    assert any("FROM loom.search_trace_log" in sql for sql, _ in client.sent)


async def _conversation_marks(client: _SettingsRecorder) -> None:
    """A user erasure's mark of the conversation indexes it drops: the namespaces of the
    user's copies, and the state of a namespace where the user saved a message."""
    conversations = CLASS_INDEXES["conversations"]

    async def erased_messages(org: str) -> steps_pg.ErasedMessages:
        return steps_pg.ErasedMessages(saved=[("team", "t-1", "agent", "m-1")], released=[])

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(steps_pg, "erased_messages", erased_messages)
        await saga_steps._step_mark_conversation_class_vectors_by_user("acme", "ada")
    index_state.forget(conversations, "acme")  # the fresh read is kept as the org's state
    # The recorder keeps a statement's first 120 characters, which end before the state
    # read's table: it is the one statement that selects a slot.
    assert any(sql.startswith("SELECT namespace, slot, value") for sql, _ in client.sent)


async def _entry_list(client: _SettingsRecorder) -> None:
    """The spellings a user erasure matches an entry of another caller's ledger row by,
    read from the saga: the ties of the user's account in any state, the accounts that
    hold each spelling, the verified aliases of that account, and the accounts that
    decide an alias's admission. The recorder answers one account for the user id and one
    verified alias of it, so all four are sent."""
    record = client.query_all
    account = {"owner_email": "ada", "contact_email": "ada@example.com"}
    alias = {"org": "acme", "person": "ada", "address": "ada@old.example.com"}
    alias |= {"origin": alias_rows.ADMIN, "state": alias_rows.VERIFIED, "version": 1}

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        await record(sql, params, settings, **kw)
        if "FROM loom.person_aliases" in sql:
            return [alias]
        return [account | {"active": True, "verified": True}]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        named = await saga_steps.naming_spellings("acme", "ada", ["ada"])
    assert named == ["ada", "ada@example.com", "ada@old.example.com"]
    assert len(client.sent) == 4


async def _users_spellings(client: _SettingsRecorder) -> None:
    """The spellings a user erasure selects by, read from the saga: the ties of the user
    id, then the accounts that hold each tied spelling. The recorder answers one account
    with an email, so both are sent: the list holds the email the account holds verified,
    and not the one it stores unverified."""
    record = client.query_all
    account = {"owner_email": "ada", "contact_email": "ada@example.com", "active": True}
    stored = {"verified": True}

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        await record(sql, params, settings, **kw)
        return [account | stored]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        spellings = await saga_steps.folded_spellings("acme", "ada")
        assert spellings == ["ada", "ada@example.com"]
        assert len(client.sent) == 2
        stored["verified"] = False
        assert await saga_steps.folded_spellings("acme", "ada") == ["ada"]
    assert len(client.sent) == 4


async def _speaker_census(client: _SettingsRecorder) -> None:
    """The speaker erasure's census of one decision the saga recorded, of one it kept with
    an earlier version scrubbed, a proposal deleted and the person's keys cleared, of the
    turns stored beside an erased shadow row, and of the code rows of a person matched by
    an upstream id: the logins a step read before are read again."""
    kept = ("docs", "notes", "-", "-", "decision-2")
    change = {"scrub": {"00000000-0000-0000-0000-0000000000a1": [3]}, "proposals": ["p1"]}

    async def recorded(kind: str, namespace: str | None, **_: Any) -> AsyncIterator[list[Item]]:
        if kind == "decision":
            yield [decision_item(("docs", "notes", "-", "-", "decision-1"))]
        if kind == speaker_items.DECISION_KEPT:
            value = speaker_items.dumps({**change, "clear": True})
            yield [(kind, "docs", speaker_items.key_text(kept), value)]
        if kind == speaker_derived.ITEM:
            # An erased shadow row, whose capture's turns are counted again.
            yield [(kind, _SHADOW_ROW[0], *_shadow_erase(through=2))]

    async def values(kind: str, namespace: str, keys: Any) -> dict[str, str]:
        return {}

    run = SimpleNamespace(
        org="acme",
        scope=SimpleNamespace(namespaces=("docs",), emails=(), person_keys=("pk-1",)),
        namespaces=(),
        recorded=recorded,
        values=values,
        person=HashedPerson(
            "acme", frozenset(), frozenset(), frozenset(), uids=frozenset({"a" * 64})
        ),
        principals={},
        code_logins=("read-before",),
        owner_keys=None,
        code_namespaces=lambda: ["docs"],
    )
    run.logins = lambda: speaker_saga.SpeakerRun.logins(run)  # type: ignore[arg-type]
    run.person_keys = lambda: speaker_saga.SpeakerRun.person_keys(run)  # type: ignore[arg-type]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, _SHADOW_TURNS, []))
        await speaker_saga.speaker_residue(run)  # type: ignore[arg-type]
    assert any("lowerUTF8(author) AS login" in sql for sql, _ in client.sent)
    # The kept decision's reads and the shadow row's turns' counts are among those checked.
    for table in ("loom.decision_proposals", "loom.memory_record_fields", "loom.memory FINAL"):
        assert any(f"count() AS n FROM {table}" in sql for sql, _ in client.sent), table
    for table in ("loom.memory_chunks", "loom.memory_evidence"):
        assert any(f"count() AS n FROM {table} " in sql for sql, _ in client.sent), table


Rows = list[dict[str, Any]]


def _answering(
    client: _SettingsRecorder,
    answers: Mapping[str, Rows | Callable[[dict[str, Any]], Rows]],
    read: list[str],
) -> Callable[..., Awaitable[Rows]]:
    """`client.query_all`, answering a statement that names a marker of `answers` with its
    rows, or with the rows a function of the statement's parameters gives, and keeping
    every statement's text in `read`."""
    record = client.query_all

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> Rows:
        rows = await record(sql, params, settings, **kw)
        read.append(sql)
        answer = next((a for marker, a in answers.items() if marker in sql), rows)
        return answer(params or {}) if callable(answer) else answer

    return query_all


def _speaker_run(*listed: str) -> speaker_saga.SpeakerRun:
    """A speaker run in one scope namespace whose request selects the person in each
    address of `listed`. It reads the saga's items through the client, so the selection
    and the labels the preview showed are statements the funnel checks (the preview record
    it reads holds nothing). Her code login and person keys were read before."""
    req = sw.request(selection={sw.NS: {uri: ["Ana Ruiz"] for uri in listed}})
    return dataclasses.replace(
        sw.run_of(sw.stored(req)), code_logins=("ana",), owner_keys=frozenset({"pk-1"})
    )


async def _speaker_selection(client: _SettingsRecorder) -> None:
    """A speaker run's read of a namespace's selection and of the labels its preview
    showed, read once with no block open: the run keeps it for whichever step reads it
    first (`speaker.rewrite` reads it outside any block), and the judgement of the
    decisions, the version purge and the census decide by what it kept."""
    uri = "zoom://acme/meetings/planning"
    run = _speaker_run(uri)
    assert list(await run.selection(sw.NS)) == [uri]
    assert await run.shown(sw.NS) == {}
    assert len(client.sent) == 1, client.sent


async def _speaker_quoting_below(client: _SettingsRecorder) -> None:
    """The judgement `speaker.purge_versions` runs before it purges every row of an
    address: the selection and the labels the preview showed, which judge a turn below a
    head, the served decision edge citing a version of it, the map of that version, where
    the person speaks, and the decision's row, under the key's other name too where the
    namespace's name holds none. What it answers is purged for good."""
    uri = "zoom://acme/meetings/planning"
    said = sw.meeting(uri, [("Ana Ruiz", sw.SHIP)], revision=1)
    edge = sw.mined_edge(sw.decision("k1", uri), sw.NS, uri, 1, 1)
    answers = {
        "FROM loom.decision_sources": [decision_sources._row(edge, 1) | {"changed_at": sw.WHEN}],
        "FROM loom.discussion_turns": [
            dict(discussion_turns.turn_row(said.row, said.turn_map, version=1))
        ],
    }
    read: list[str] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        await speaker_saga._purge_quoting_below(_speaker_run(), sw.NS, {uri: None})
    # The preview record the selection and the labels shown come from, the edge, the map
    # it cites, then the row of the decision quoting her there and, with none there, its
    # row under the key's other name, where a labelled write stores a decision.
    assert "loom.speaker_erasure_items" in read[0], read
    assert ["loom.decision_sources" in r for r in read[1:]] == [True, False, False, False], read
    assert "loom.discussion_turns" in read[2], read
    assert all("FROM loom.memory" in r for r in read[3:]), read


async def _speaker_recorded_decisions(client: _SettingsRecorder) -> None:
    """`speaker.decisions` in one namespace: the selection, which lists one document, its
    page loaded live, then deleted, where it has no head either, and the edges citing any
    version of it; the decisions mined late from a document the saga recorded, and those
    read back from the changes the person authored. The step records and purges what they
    answer."""
    uri = "zoom://acme/meetings/planning"
    document = [{"namespace": sw.NS, "key": uri, "value": '{"rev": 3}'}]
    read: list[str] = []
    answers = {
        # The saga's record of the document; the preview record holds nothing.
        "FROM loom.speaker_erasure_items": lambda p: document if p["kind"] == "document" else [],
        "FROM loom.code_pr_history": [{"pr_number": 7}],
    }
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        patch.setattr(person_rows, "citation_repositories", lambda org: {sw.NS: "acme/app"})
        await speaker_saga._record_decisions(_speaker_run(uri), sw.NS)
    # The selection first, then the listed page's two loads, the edges citing the document
    # with no head, the late edges, the changes the person authored and the edges reading
    # them back.
    assert "loom.speaker_erasure_items" in read[0], read
    assert sum("FROM loom.documents" in r for r in read) == 2, read
    assert sum("FROM loom.decision_sources" in r for r in read) == 3, read
    assert any("loom.code_pr_history" in r for r in read), read


async def _speaker_gone_judgement(client: _SettingsRecorder) -> None:
    """`speaker.rewrite`'s judgement of a listed document that has no head: the passages
    its preview showed there, their runs, and every stored copy of the address, of which
    one still holds a run of her turn. The step records what it answers, `erased` here
    (every row of the address purged), else `already_removed`."""
    uri = "zoom://acme/meetings/planning"
    record = {
        PREVIEW_DOC: {"turns": [{"hash": "t1", "id": "p1"}]},
        PREVIEW_RUNS: runs_record(sw.ORG, {"t1": sw.SHIP}),
    }
    answers = {
        "FROM loom.speaker_erasure_items": lambda p: [
            {"key": uri, "value": dumps(record[p["kind"]])}
        ],
        "FROM loom.documents": [{"source_uri": uri, "kept": sw.SHIP, "cut": 0}],
    }
    read: list[str] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        held = await speaker_saga._copies_holding(_speaker_run(uri), sw.NS, {uri: None})
    assert held == {uri}
    # The preview record's passages and their runs, then the address's stored copies.
    assert ["loom.speaker_erasure_items" in r for r in read] == [True, True, False], read


async def _speaker_held_addresses(client: _SettingsRecorder) -> None:
    """The saga's read of the addresses of a page it holds: the items it listed `held`,
    then the wait rows of the erasure at those addresses, read at sequential consistency
    for the run's org, the page's namespace and the erasure. An address both name is left
    by `speaker.purge_versions` and the census to the release of its hold; a listed one no
    wait row names is among the page's unheld."""
    uri = "zoom://acme/meetings/planning"
    waiting = {"erasure_id": sw.ERASURE_ID, "source_uri": uri, "state": "waiting"}
    bound = {"org": sw.ORG, "ns": sw.NS, "eid": sw.ERASURE_ID, "uris": [uri]}

    def of_the_run(rows: Rows) -> Callable[[dict[str, Any]], Rows]:
        """`rows` for a statement bound to the run's org, the page's namespace, the
        erasure and the listed address; no row for any other."""
        return lambda p: rows if all(p.get(k) == v for k, v in bound.items()) else []

    for rows, unheld in (([waiting], []), ([], [uri])):
        answers: dict[str, Rows | Callable[[dict[str, Any]], Rows]] = {
            "FROM loom.speaker_erasure_items": [{"key": uri, "value": ""}],
            "FROM loom.erasure_hold_waits": of_the_run(rows),
        }
        read: list[str] = []
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(client, "query_all", _answering(client, answers, read))
            assert await speaker_saga._unheld(_speaker_run(uri), sw.NS, {uri: {}}) == unheld
        # The items listed `held`, then the wait rows at those addresses.
        assert ["loom.speaker_erasure_items" in r for r in read] == [True, False], read
        assert "FROM loom.erasure_hold_waits" in read[1], read
        sequential = [s.get("select_sequential_consistency") for _sql, s in client.sent[-2:]]
        assert sequential == [1, 1], client.sent[-2:]


async def _speaker_preview_copy(client: _SettingsRecorder) -> None:
    """`speaker.suppress`'s copy of the preview record under the erasure's id: the
    record's marker, young enough to copy, then each kind of its rows a page at a time, a
    short page ending the kind. Every step erases by the copy: a listed document it misses
    leaves the selection."""
    uri = "zoom://acme/meetings/planning"
    marker = dumps({"at": naive_utc_now().isoformat()})
    rows = {
        PREVIEW_NAMESPACE: [{"namespace": sw.NS, "key": "", "value": marker}],
        PREVIEW_DOC: [{"namespace": sw.NS, "key": uri, "value": dumps({"matched": []})}],
    }
    answers = {"FROM loom.speaker_erasure_items": lambda p: rows.get(p["kind"], [])}
    read: list[str] = []
    copied: list[Item] = []

    async def record(items: Sequence[Item]) -> None:
        copied.extend(items)

    run = sw.run_of(sw.stored(sw.request(preview_id=sw.PREVIEW_ID)))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        patch.setattr(run, "record", record)
        await speaker_saga._copy_preview(run)
    # The document, then the namespace's marker, last.
    assert [(kind, key) for kind, _ns, key, _v in copied] == [
        (PREVIEW_DOC, uri),
        (PREVIEW_NAMESPACE, ""),
    ]
    # The saga's person row and the record's (none, so no added row is read), the marker,
    # then a page of each kind of row.
    assert len(read) == 2 + 1 + len(PREVIEW_ROWS), read


async def _speaker_preview_held(client: _SettingsRecorder) -> None:
    """Whether a stored speaker scope's saga can still erase by its preview record, for a
    namespace whose record is past its TTL and whose copy the saga holds: the record's
    marker, then the copy's. A saga answered lost is listed for re-issue, and its
    `speaker.suppress` fails `preview_stale`."""
    copy = [{"namespace": sw.NS, "key": "", "value": "{}"}]
    answers = {
        "FROM loom.speaker_erasure_items": lambda p: copy if p["id"] == sw.ERASURE_ID else []
    }
    read: list[str] = []
    scope = sw.stored(sw.request(preview_id=sw.PREVIEW_ID))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        assert not await speaker_saga.preview_lost(sw.ORG, sw.ERASURE_ID, scope)
    assert len(read) == 2, read


async def _speaker_prepare_record(client: _SettingsRecorder) -> None:
    """A confirmation's read of one namespace's preview record: its marker, young enough to
    confirm, then the documents it listed, which the confirmation judges and erases."""
    uri = "zoom://acme/meetings/planning"
    marker = dumps({"at": naive_utc_now().isoformat()})
    rows = {
        PREVIEW_NAMESPACE: [{"namespace": sw.NS, "key": "", "value": marker}],
        PREVIEW_DOC: [{"namespace": sw.NS, "key": uri, "value": dumps({"matched": []})}],
    }
    answers = {"FROM loom.speaker_erasure_items": lambda p: rows.get(p["kind"], [])}
    read: list[str] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        record = await speaker_items.read_preview(sw.ORG, sw.PREVIEW_ID, sw.NS, ch=client)  # type: ignore[arg-type]
    assert record == {uri: {"matched": []}}
    assert len(read) == 2, read


async def _speaker_upstream_keys(client: _SettingsRecorder) -> None:
    """A person erasure preview's read of the person keys that the person's upstream ids
    name in each searched source's identity stream: the confirmation stores them and clears
    them from the decisions it reaches, and its census counts by the same keys."""

    async def kinds(org: str, namespace: str) -> dict[str, Any]:
        return {"employee": SimpleNamespace(person=True)}

    srcs = SimpleNamespace(active=[SimpleNamespace(namespace="docs", kind="slack", name="chat")])
    ids = SimpleNamespace(chat=(SimpleNamespace(kind="slack", id="u01"),), items=())
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(person_identity, "load_entity_kinds", kinds)
        await speaker_preview._upstream_keys("acme", srcs, ids, {"docs"})  # type: ignore[arg-type]
    assert any("FROM loom.entity_records FINAL" in sql for sql, _ in client.sent)


async def _speaker_people_fields(client: _SettingsRecorder) -> None:
    """The speaker erasure's read of the decisions whose people fields hold the person's
    keys: each namespace's keys a page at a time, for an org-wide confirmation the
    namespaces holding a decision record, and the read of which of them a read serves,
    which decides whether the confirmation may delete them, then their judgement."""
    key = ("docs", "notes", "-", "-", "decision-3")
    real_holding, real_served = decision_purge_store.keys_holding, speaker_decisions.served_keys
    served: list[list[Any]] = []

    # The first page answers one decision after sending its statement, so the reads after
    # it run too.
    async def keys_holding(*a: Any, after: Any, **kw: Any) -> list[Any]:
        await real_holding(*a, after=after, **kw)
        return [key] if after is None else []

    async def served_keys(org: str, keys: Any) -> set[Any]:
        served.append(list(keys))
        return await real_served(org, keys)

    async def values(*_a: Any, **_kw: Any) -> dict[str, str]:
        return {}

    async def record(*_a: Any, **_kw: Any) -> None:
        return None

    person = HashedPerson("acme", frozenset(), frozenset(), frozenset())
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(decision_purge_store, "keys_holding", keys_holding)
        patch.setattr(speaker_decisions, "served_keys", served_keys)
        for reach in ("scope", "org"):
            run = SimpleNamespace(
                org="acme",
                scope=SimpleNamespace(namespaces=("docs",), decisions_reach=reach),
                namespaces=("docs",),
                person=person,
                values=values,
                record=record,
            )
            await speaker_saga._record_holding(run, frozenset({"pk-1"}))  # type: ignore[arg-type]
    assert served == [[key], [key]]
    for sql in (
        "SELECT DISTINCT memory_key, identity_agent",
        "SELECT DISTINCT namespace FROM loom.memory_records",
    ):
        assert any(sent.startswith(sql) for sent, _ in client.sent), sql


async def _speaker_kept_decisions(client: _SettingsRecorder) -> None:
    """The reads that decide what a person erasure changes on a decision it keeps: the
    writers at its key and their rows, whose review leases its writes hold, the stored
    records it judges by, the records it rewrites, the active record and the edges a
    version stamp left, the memory ids of the scrubbed memory versions and the version
    each redacts, the proposals still stored, and the live rows holding the person's
    people tags and their heads."""
    key = ("docs", "notes", "-", "-", "decision-2")
    rid = "00000000-0000-0000-0000-0000000000a1"
    real_ids, real_heads = decision_purge_store.version_ids, decision_purge_store.tagged_heads

    async def stamp(*_a: Any, **_kw: Any) -> int:
        return 0

    # Each read sends its statement, then answers a row, so the reads after it run too.
    async def version_ids(*a: Any, **kw: Any) -> dict[Any, str]:
        await real_ids(*a, **kw)
        return {(key, 3): "00000000-0000-0000-0000-0000000000b2"}

    async def tagged_heads(*a: Any, **kw: Any) -> list[Any]:
        await real_heads(*a, **kw)
        return [("acme", *key)]

    async def redact_version(*_a: Any, **_kw: Any) -> Any:
        return SimpleNamespace(refused_head=False)

    @asynccontextmanager
    async def review_lease(*_a: Any, **_kw: Any) -> AsyncIterator[None]:
        yield

    person = HashedPerson("acme", frozenset(), frozenset(), frozenset())
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(speaker_decisions, "review_lease", review_lease)
        async with speaker_decisions.rewrite_lease("acme", key):
            pass
        patch.setattr(speaker_decisions.store, "stamp_versions", stamp)
        patch.setattr(decision_purge_store, "version_ids", version_ids)
        patch.setattr(decision_purge_store, "tagged_heads", tagged_heads)
        patch.setattr(curation, "redact_version", redact_version)
        await speaker_decisions.judge_keys(
            "acme",
            [key],
            speaker_decisions.quoted_in({}),
            person_keys=("pk-1",),
            needles=person.needles,
        )
        await speaker_decisions.restamp_kept("acme", key, {rid}, person_keys=("pk-1",))
        await speaker_decisions.scrub_versions("acme", key, {rid: (3,)}, redacted_by="erasure")
        await speaker_decisions.delete_proposals("acme", key, ["p1"])
        await decision_purge.clear_people("acme", key, ("pk-1",))
    for sql in (
        "SELECT namespace, agent, user_id, session_id, memory_key, maxIf(updated_at",
        "SELECT DISTINCT memory_key, identity_agent, user_id, session_id FROM loom.memory_records",
        "SELECT toString(record_id) AS rid",
        "SELECT DISTINCT namespace, agent, user_id, session_id, memory_key, version",
        "SELECT org, toString(memory_id) AS memory_id, namespace",
        "SELECT count() AS n FROM loom.decision_proposals",
        "SELECT namespace, agent, user_id, session_id, memory_key FROM loom.memory FINAL",
        "SELECT memory_id, org, namespace, agent, user_id, session_id, memory_key",
    ):
        assert any(sent.startswith(sql) for sent, _ in client.sent), sql


async def _speaker_release(client: _SettingsRecorder) -> None:
    """The speaker runner of a released hold, which reports a document erased."""
    doc = "doc://acme/meetings/planning"

    async def entry(org: str, namespace: str, entry_id: str) -> SimpleNamespace:
        return SimpleNamespace()

    rows = [{"source_uri": doc, "suppression_entry": "entry-1"}]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(speaker_entries, "entry", entry)
        await speaker_saga.erase_released("acme", "docs", [doc], erasure_id="e-1", rows=rows)


async def _speaker_derived_release(client: _SettingsRecorder) -> None:
    """The release runners of a person erasure's held derived documents, which read the
    holds and the rows a release deletes: the whole document, or its quoting revisions."""
    doc = "doc://acme/notes"
    rows = [{"source_uri": doc, "decision_keys": ["revision:1"]}]
    await speaker_derived.release_scrub("acme", "docs", [doc], erasure_id="e-1", rows=rows)
    await speaker_derived.release_erase("acme", "docs", [doc], erasure_id="e-1", rows=rows)


async def _speaker_derived_step(client: _SettingsRecorder) -> None:
    """`speaker.derived` over one recorded memory built from a listed document: the
    record's pages, the source's selection, runs and loads, the row's head and its stored
    versions; then the recorded erase, whose judged head a write moved (the head read and
    the version above it), judged again and kept, and the counts. The step erases, scrubs
    and keeps by what they answer."""
    uri = "zoom://acme/meetings/planning"
    key = derived_rows.memory_key_text("memory", (sw.NS, "bot", "-", "-", "notes/ship"))
    sources = [[sw.NS, uri]]
    derived = {"kind": "memory", "namespace": sw.NS, "sources": sources}
    record = {
        PREVIEW_DERIVED: {"key": key, "value": dumps(derived)},
        PREVIEW_DOC: {"key": uri, "value": dumps({"matched": ["h1"]})},
        PREVIEW_RUNS: {"key": uri, "value": dumps({"runs": ["r1"]})},
        speaker_derived.ITEM: {
            "key": key,
            "value": dumps({**derived, "action": "erase", "head": 1}),
        },
    }

    def items(p: dict[str, Any]) -> Rows:
        found = record.get(p["kind"])
        # The judged rows a page reads; none judged yet when read by key.
        if found is None or (p["kind"] == speaker_derived.ITEM and "keys" in p):
            return []
        return [{"namespace": sw.NS, **found}]

    head = {
        **dict(
            zip(
                ("namespace", "agent", "user_id", "session_id", "memory_key"),
                (sw.NS, "bot", "-", "-", "notes/ship"),
                strict=True,
            )
        ),
        "memory_id": "m-1",
        "top": 2,
        "value": '"Kept for later"',
        "label_set_id": 0,
        "gone": False,
        "tombstoned": False,
        "sensitivity": "",
    }
    answers = {"FROM loom.speaker_erasure_items": items, "max(version) AS top": [head]}
    read: list[str] = []
    one = client.query_one

    async def head_read(sql: str, *args: Any, **kw: Any) -> dict[str, Any] | None:
        # The erase's head read by key finds no row at the judged version.
        row = await one(sql, *args, **kw)
        return None if "memory_key = {key:String}" in sql else row

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        patch.setattr(client, "query_one", head_read)
        assert await speaker_derived.step(_speaker_run()) == 1
    assert sum("max(version) AS top" in r for r in read) == 2, read
    assert any("HAVING max(redacted_at IS NOT NULL) = 0" in r for r in read), read


# A shadow row a capture drawn from per-item reads stored, and the turn it stored beside it
# under the row's user, which its links name and one chunk copies (`apart_turns`).
_SHADOW_ROW = (shadow_of(sw.NS), "bot", "p1", "s1", "notes/ship")
_SHADOW_TURN = "00000000-0000-0000-0000-0000000000e1"
_SHADOW_TURNS: dict[str, Rows] = {
    "FROM loom.memory_belief_sources": [
        {"namespace": _SHADOW_ROW[0], "session_id": "s1", "user_id": "p1", "eid": _SHADOW_TURN}
    ],
    "FROM loom.memory_chunk_sources": [
        {
            "session_id": "s1",
            "chunk_index": 0,
            "sha": "a" * 64,
            "eid": _SHADOW_TURN,
            "agent": "a",
            "user_id": "p1",
        }
    ],
}


def _shadow_erase(**value: Any) -> tuple[str, str]:
    """The saga's item key and value of an erase of `_SHADOW_ROW` judged at its head 1."""
    key = derived_rows.memory_key_text("memory", _SHADOW_ROW)
    return key, dumps({"kind": "memory", "action": "erase", "head": 1, **value})


async def _speaker_derived_shadow_step(client: _SettingsRecorder) -> None:
    """`speaker.derived` over one recorded erase of a shadow row whose head is ended at the
    judged version: its versions, then the turns its capture stored beside it, the links
    that name them and the chunks that copy them, each table's count and its delete. The
    step deletes by what the counts answer."""
    key, value = _shadow_erase()

    def items(p: dict[str, Any]) -> Rows:
        if p["kind"] != speaker_derived.ITEM or "keys" in p:
            return []
        return [{"namespace": _SHADOW_ROW[0], "key": key, "value": value}]

    one = client.query_one

    async def counted(sql: str, *args: Any, **kw: Any) -> dict[str, Any]:
        row = await one(sql, *args, **kw)
        # Each table holds a row of the turns, so each is deleted.
        held = ("count() AS n FROM loom.memory_chunks ", "count() AS n FROM loom.memory_evidence ")
        return {"n": 1} if any(table in sql for table in held) else row

    answers = {"FROM loom.speaker_erasure_items": items, **_SHADOW_TURNS}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, []))
        patch.setattr(client, "query_one", counted)
        # The head read is the step funnel's above: here it is already ended at version 1.
        patch.setattr(derived_erasure, "tombstone", AsyncMock(return_value=1))
        assert await speaker_derived.step(_speaker_run()) == 1
    for table in ("loom.memory_chunks", "loom.memory_evidence"):
        assert any(sql.startswith(f"DELETE FROM {table} ") for sql, _ in client.sent), table


async def _speaker_outside_judgement(client: _SettingsRecorder) -> None:
    """`speaker.decisions`' judgement of the copies left outside a reach: a decision of the
    preview record, on its listed source's runs; one an earlier erasure left that the reach
    holds; and one the confirmation leaves, naming the person, its texts and its sources'
    runs read to record it. Then the copies the step counts for its receipt, those it
    marks once purged, and those a replay writes again. The step purges, keeps, records
    and marks by what they answer."""
    uri = "zoom://acme/meetings/planning"
    here = key_text((sw.NS, "extractor", "-", "-", "k1"))
    there = key_text(("ops", "extractor", "-", "-", "k2"))
    earlier = "9b0e4c1d-2a3f-4b5c-8d6e-7f8091a2b3c4"  # the erasure that left `there`
    items = {
        PREVIEW_DERIVED: (sw.NS, here, {"kind": "decision", "source_keys": [uri]}),
        PREVIEW_DOC: (sw.NS, uri, {"matched": ["h1"]}),
        PREVIEW_RUNS: (sw.NS, uri, {"runs": ["r1"]}),
        speaker_outside.LEFT: ("ops", there, {"kind": "decision", "basis": "names", "version": 1}),
        speaker_outside.JUDGED: (
            "ops",
            outside_rows.judged_item_key(there, earlier),
            {"kind": "decision"},
        ),
    }

    def item(p: dict[str, Any]) -> Rows:
        if (found := items.get(p["kind"])) is None:
            return []
        ns, key, value = found
        return [{"namespace": ns, "key": key, "value": dumps(value)}]

    held = {
        "namespace": "ops",
        "row_key": there,
        "erasure_id": earlier,
        "kind": "decision",
        "basis": "quotes",
        "label_set_id": 0,
        "per_item": 0,
        "mirror_line": "",
        "person_sha256": [],
        "runs_sha256": [],
        "recorded_at": sw.WHEN,
        "removed_by": "",
    }
    answers = {"FROM loom.speaker_erasure_items": item, "FROM loom.speaker_outside_rows": [held]}
    found = dataclasses.replace(sw.decision("k2", uri, ns="ops", naming=True), sources=(uri,))
    run = _speaker_run()
    read: list[str] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        await speaker_outside.judge_decisions(run, [(sw.NS, found)], lambda: speaker_saga.Runs(run))
        await speaker_outside.note_recorded(run, "speaker.decisions", ("decision",))
        await speaker_outside.mark(run, ("decision",))
        await speaker_outside.restore(run, ("decision",))
    # The copies earlier erasures left, then the row the mark reads; the record's source
    # and the left decision's, loaded live then deleted, once each.
    assert sum("FROM loom.speaker_outside_rows" in r for r in read) == 2, read
    assert sum("FROM loom.documents" in r for r in read) == 4, read
    assert run.detail["outside_recorded"] == {"speaker.decisions": 1}


def _gated_scope() -> SpeakerScope:
    """A confirmation's scope of the preview `sw.PREVIEW_ID` that includes a mirror line."""
    mirrors = {"acl-0123456789abcdef01234567": "include"}
    req = sw.request(preview_id=sw.PREVIEW_ID, namespaces=["docs"], mirrors=mirrors)
    return parse_speaker_scope(json.dumps(req))


async def _speaker_derived_gate(client: _SettingsRecorder) -> None:
    """The confirmation gate's read of whether a preview record holds a derived row: a
    short answer lets a replica without `speaker.derived` run the saga."""
    assert not await speaker_derived.holds_derived("acme", _gated_scope())


async def _speaker_per_item_gate(client: _SettingsRecorder) -> None:
    """The confirmation gate's reads of whether a preview record holds a per-item derived
    row or a copy of the person's behind a mirror line: a short answer lets a replica that
    keeps a row built from a copy run the saga."""
    assert not await speaker_derived.holds_per_item("acme", _gated_scope())


async def _person_export_per_item_added(client: _SettingsRecorder) -> None:
    """The person export's read of which added rows the preview recorded as a per-item
    derived row, which it leaves out when the request admits no per-item row: a short
    answer serves one."""
    rows = [("ops", "upload://ops/notes", {"kind": "document"})]
    assert await speaker_added.recorded_per_item("acme", sw.PREVIEW_ID, rows) == set()


async def _speaker_added_step(client: _SettingsRecorder) -> None:
    """`speaker.added` over a kept memory and document its requester added from the
    identifier search: the saga's copy of the record and the outcomes recorded, the
    document's head and holds, the memory's versions to redact once its head is
    tombstoned, and the counts. The step erases and records by what they answer."""
    memory_id = "11111111-1111-4111-8111-111111111111"
    memory = {"kind": "memory", "label": "erased_whole", "mkey": ["agent", "-", "-", "fact"]}
    added = [
        {"namespace": "ops", "key": memory_id, "value": dumps({**memory, "memory_id": memory_id})},
        {
            "namespace": "ops",
            "key": "upload://ops/notes",
            "value": dumps({"kind": "document", "label": "erased_whole"}),
        },
    ]
    answers = {
        "FROM loom.speaker_erasure_items": lambda p: added if p["kind"] == PREVIEW_ADDED else []
    }
    read: list[str] = []

    async def tombstone_id(org: str, key: Any, **_: Any) -> bool:
        return False

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        patch.setattr(derived_erasure, "tombstone_id", tombstone_id)
        assert await speaker_added.step(_speaker_run()) == 0
    assert any(derived_rows._UNREDACTED_BY_IDS == r for r in read), read


async def _label_reached_release(client: _SettingsRecorder) -> None:
    """The release runner of a label namespace erasure's held document in a derived shadow,
    written again during the hold: it reads the holds and the versions stored, then the
    labels of the named versions and the episodes of those labels no other version
    carries, deleting them, and runs the steps of those versions alone."""
    doc = "doc://acme/notes"
    rows = [{"source_uri": doc, "decision_keys": label_reach.version_keys([1])}]
    mark = "00000000-0000-4000-8000-000000000001"
    answers: dict[str, Rows] = {
        "groupUniqArray(version) AS versions": [{"source_uri": doc, "versions": [1, 2]}],
        "DISTINCT source_uri, label_set_id, reach_removed": [
            {"source_uri": doc, "label_set_id": 9, "reach_removed": []}
        ],
        "AS mark FROM loom.document_marks": [{"source_uri": doc, "cause": "code", "mark": mark}],
    }
    read: list[str] = []

    @asynccontextmanager
    async def lease(org: str, ns: str, *, wait_s: float = 0.0) -> AsyncIterator[bool]:
        yield True

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        patch.setattr(vector_ivf_maintenance, "clusters_lease", lease)
        await label_reach.release_reached(
            "acme", "team~derived", [doc], erasure_id="e-1", rows=rows
        )
    assert any("DISTINCT source_uri, label_set_id, reach_removed" in sql for sql in read)
    assert any("AS mark FROM loom.document_marks" in sql for sql in read)


async def _hold_release_residue(client: _SettingsRecorder) -> None:
    """The count of a released document's rows that the release runner reads before
    reporting it erased."""
    doc_filter = include(chunks, [("docs", "doc://a")], [1], [11], [])
    assert doc_filter is not None
    keys = ReleaseKeys(doc_filter, versions={11: "doc://a"})
    await census.document_residue("acme", "namespace", "docs", keys, ch=client)  # type: ignore[arg-type]


async def _erasable_pages(client: _SettingsRecorder) -> None:
    """The pages of a held namespace's unheld documents, which an erasure beside a legal
    hold deletes under include filters: the read of the first page, which lists none."""
    pages = steps_held.erasable_pages(
        "acme",
        "user_id",
        "ada",
        HeldScope(namespaces=("legal",)),
        user_id="ada",
        spellings=["ada"],
        ch=client,  # type: ignore[arg-type]
    )
    assert [page async for page in pages] == []


async def _facet_mirror_lists(client: _SettingsRecorder) -> None:
    """The access-list groups a search's facet counts admit a mirror's copies by, drained
    off their stream: sent read-only, so ClickHouse stops the statement when the stream
    is closed, with the timeout its caller gives, whole seconds as an int."""
    groups = document_facets.mirror_groups(
        ["org = {org:String}", "namespace IN {nss:Array(String)}"],
        {"org": "acme", "nss": ["acl-mirror"]},
        mirrors=["acl-mirror"],
        source_tags=["source-id:s1"],
        coarse=["anyone"],
        timeout_s=30.0,
        ch=client,  # type: ignore[arg-type]
    )
    assert [group async for group in groups] == []
    ((_, sent),) = client.sent
    assert sent["use_query_condition_cache"] == 0 and sent["readonly"] == 2
    assert sent["max_execution_time"] == 30 and type(sent["max_execution_time"]) is int


async def _stored_episode_labels(client: _SettingsRecorder) -> None:
    """The newest stored label of each episode of a shadow document a wave writes, read at
    sequential consistency: a replica behind the newest version reads none or an older
    label, and the version written next would take the head's label in its place."""
    await document_marks.episode_labels(
        [("acme", "team~derived", "a.md", "code", "00000000-0000-4000-8000-000000000001")],
        ch=client,  # type: ignore[arg-type]
    )
    assert [s.get("select_sequential_consistency") for _, s in client.sent] == [1]


async def _shadow_parse_stamps(client: _SettingsRecorder) -> None:
    """Which text the stored parse of each shadow document a wave writes no parse of was
    taken from, read at sequential consistency: a replica behind reads the replaced
    document's parse, or none, and the wave's episode versions would be served or withheld
    by a parse no longer in force."""
    await document_parses.text_stamps(
        "acme",
        [("team~derived", "a.md")],
        ch=client,  # type: ignore[arg-type]
    )
    assert [s.get("select_sequential_consistency") for _, s in client.sent] == [1]


async def _shadow_version_labels(client: _SettingsRecorder) -> None:
    """The label of the version a shadow document's parse in force was taken from, when it
    is not the head's text: what a new episode raised from that parse carries, which a
    reach erasure of that version finds it by. Read at sequential consistency."""
    await documents.labels_of_versions(
        "acme",
        [("team~derived", "a.md", 3)],
        ch=client,  # type: ignore[arg-type]
    )
    assert [s.get("select_sequential_consistency") for _, s in client.sent] == [1]


async def _held_originals(client: _SettingsRecorder) -> None:
    """A document purge's hold read: the count of the namespace's active holds, sent and
    then answered as one hold, and the originals the stored versions of its held
    documents name. Both statements read at sequential consistency."""

    async def one_hold(org: str, namespace: str, *, ch: Any = None) -> int:
        await _active_count(org, namespace, ch=ch)
        return 1

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(legal_holds, "active_count", one_hold)
        await legal_holds.held_originals("acme", "docs", ["a" * 64], ch=client)  # type: ignore[arg-type]
    count, originals = (sql for sql, _ in client.sent)
    assert "count() AS n FROM loom.legal_holds" in count
    assert "arrayJoin([blob_path, artifact_sha256])" in originals
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


async def _held_originals_under_postgres(client: _SettingsRecorder) -> None:
    """A document purge's hold read under the Postgres authority, for a hash the originals
    statement leaves: after the count and the originals, the namespace's hold rows, sent
    and then answered as one hold on a source, and the addresses whose stored versions
    name the hash, sent and then answered as one address, whose head committed in
    Postgres the hold may cover. All four statements read at sequential consistency."""
    addresses_naming = legal_holds.addresses_naming

    async def one_hold(org: str, namespace: str, *, ch: Any = None) -> int:
        await _active_count(org, namespace, ch=ch)
        return 1

    async def hold_on_a_source(org: str, namespace: str, *, ch: Any = None) -> list[dict[str, Any]]:
        await _active_rows(org, namespace, ch=ch)
        at, by = datetime(2026, 12, 3, 9, 30), "human:ana@acme.com"
        row = {"org": org, "namespace": namespace, "hold_no": 1, "state": "active"}
        row |= {"reason": "M", "targets": [("source", "plans", "")], "version": 1}
        row |= {"placed_by": by, "placed_at": at, "updated_by": by, "updated_at": at}
        return [row | {"released_by": "", "released_at": None, "erased_at": None}]

    async def one_address(
        org: str, namespace: str, shas: list[str], *, ch: Any = None
    ) -> dict[str, list[str]]:
        await addresses_naming(org, namespace, shas, ch=ch)
        return {"doc://a": list(shas)}

    async def no_head(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(legal_holds.pg, "enabled", lambda: True)
        patch.setattr(legal_holds, "active_count", one_hold)
        patch.setattr(legal_holds, "addresses_naming", one_address)
        patch.setattr(legal_holds.pg_documents, "heads", no_head)
        patch.setattr(legal_holds, "active_rows", hold_on_a_source)
        await legal_holds.held_originals("acme", "docs", ["a" * 64], ch=client)  # type: ignore[arg-type]
    count, originals, holds, addresses = (sql for sql, _ in client.sent)
    assert "count() AS n FROM loom.legal_holds" in count
    assert "arrayJoin([blob_path, artifact_sha256])" in originals
    assert holds.startswith("SELECT org, namespace, hold_no, state, reason, targets")
    assert addresses.startswith("SELECT source_uri, groupUniqArray(sha) AS shas")
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


def _sequential(
    drive: Callable[[_SettingsRecorder], Awaitable[Any]],
) -> Callable[[_SettingsRecorder], Awaitable[None]]:
    """`drive`, each of whose statements reads at sequential consistency."""

    async def driven(client: _SettingsRecorder) -> None:
        await drive(client)
        plain = [sql for sql, sent in client.sent if sent.get("select_sequential_consistency") != 1]
        assert plain == [], plain

    return driven


async def _retired_purge_candidates(client: _SettingsRecorder) -> None:
    """The documents a retired-version purge may purge: one statement at sequential
    consistency."""
    await retired_purge.purgeable_documents(
        client,  # type: ignore[arg-type]
        "org-a",
        "a",
        ["doc://made-up/one"],
        deleted_before=datetime(2026, 1, 1),
        written_before=1,
    )
    assert len(client.sent) == 1
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


async def _tombstone_purge_page(client: _SettingsRecorder) -> None:
    """A page of the old-tombstone purge, with hold parameters and without: one
    statement each at sequential consistency, and the purge of the page's keys is
    called outside both scopes."""
    scopes: list[tuple[bool, bool]] = []

    async def purge(*_: Any) -> int:
        scopes.append((ch.sequential_reads_active(), ch.decision_reads_var.get()))
        return 0

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(document_purge, "purge_tombstones", purge)
        for holds in (held_params("org-a", ["a"], owners={}), None):
            page = await document_purge.purge_page(
                "org-a",
                "loom.document_parses",
                None,
                holds=holds,
                ch=client,  # type: ignore[arg-type]
            )
            assert page == (None, 0)
    assert scopes == [(False, False), (False, False)]
    assert len(client.sent) == 2
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


async def _purge_hold_check(client: _SettingsRecorder) -> None:
    """A document purge's hold check beside a hold that names a source: the head tags
    of the batch's addresses, one statement at sequential consistency."""
    record = Removal(
        removal_id="r1",
        kind="privacy",
        cause="source_removed",
        state="removed",
        source_name="",
        item_type="",
        item_time=None,
        hold_ids=(),
        pass_id="p",
        source_uri="doc://made-up/one",
    )

    async def a_hold_on_a_source(org: str, namespace: str) -> HeldSet:
        return HeldSet({"plans": (1,)}, {})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(removals_app.legal_holds, "held_set", a_hold_on_a_source)
        assert await removals_app._defer_held("org-a", "a", [record], "p", []) == ([record], 0)
    assert len(client.sent) == 1
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


def _sent_with(client: _SettingsRecorder) -> list[tuple[str, Any, Any]]:
    """What `client` recorded, in the order sent: the first 40 characters of each
    statement, the consistency and the condition cache setting it was sent with."""
    return [
        (
            sql[:40],
            sent.get("select_sequential_consistency"),
            sent.get("use_query_condition_cache"),
        )
        for sql, sent in client.sent
    ]


async def _past_time_fence_and_sizes(client: _SettingsRecorder) -> None:
    """The erasure fence of a past-time memory read, which carries the refusal sizes of
    the keys it would serve as a leg of the same statement: one statement with no key
    to probe and one with a key, each at sequential consistency."""
    probe = refusals.read_probe(("acme", "team", "ada"), ["a value"], erasure_only=False)
    for probes in ([], [probe]):
        await past_time_store.ledger_and_sizes(
            "acme",
            "team",
            1_767_200_000,
            60,
            probes,
            ch=client,  # type: ignore[arg-type]
        )
    assert [sent[1:] for sent in _sent_with(client)] == [(1, 0), (1, 0)]


async def _resolver_erasure_reads(client: _SettingsRecorder) -> None:
    """Whether an org is under erasure right before a resolver write, and the orgs a
    resolver pass and a projection repair leave out: one statement each, which asks for
    sequential consistency in its own text."""
    texts: list[str] = []

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        texts.append(sql)
        return await _SettingsRecorder.query_all(client, sql, params, settings)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        assert not await conflict_resolver.under_erasure("acme", ch=client)  # type: ignore[arg-type]
        assert await conflict_resolver.erasing_orgs(ch=client) == []  # type: ignore[arg-type]
    assert len(texts) == 2
    assert all(t.endswith("SETTINGS select_sequential_consistency = 1") for t in texts), texts


async def _hold_change_deferred_records(client: _SettingsRecorder) -> None:
    """The deferred records a hold update or release lets run, by group: one statement at
    sequential consistency, and no group where no record waits."""
    gone = ["a" * 64]
    assert await legal_holds.would_run_counts("org-a", "a", 1, gone, ch=client) == []  # type: ignore[arg-type]
    assert _sent_with(client) == [("SELECT source_name, cause, kind, count()", 1, 0)]


async def _hold_change_waiting_erasures(client: _SettingsRecorder) -> None:
    """The erasures a hold update or release lets finish: one statement at sequential
    consistency, and no erasure where no row waits."""
    gone = ["a" * 64]
    assert await _would_run_erasures("org-a", "a", 1, gone, scope=None, ch=client) == []  # type: ignore[arg-type]
    assert _sent_with(client) == [("SELECT toString(erasure_id) AS eid, any(", 1, 0)]


async def _hold_change_source_rows(client: _SettingsRecorder) -> None:
    """The row of the source a group of deferred records names, read from ClickHouse as
    under the ClickHouse authority: one statement for two groups of one source, sent with
    no consistency setting, `latest_source` and `_runnable` adding none. With no row the
    group stays, its cause having an evaluator for every kind."""
    group = ("plans", "retention", "restorable", 1, 0)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(source_store.pg, "enabled", lambda: False)
        assert await legal_holds_app._runnable("org-a", "a", [group, group]) == [group, group]
    assert _sent_with(client) == [("SELECT org, namespace, name, source_id, ", None, 0)]


def _free_record(cause: str) -> Removal:
    """One free deferred record of the source `plans`, of `cause`."""
    return Removal(
        removal_id="r1",
        kind="privacy",
        cause=cause,
        state="deferred",
        source_name="plans",
        item_type="",
        item_time=None,
        hold_ids=(),
        pass_id="",
        source_uri="doc://made-up/one",
    )


async def _released_page(namespace: str, record: Removal) -> hold_release.LegResult:
    """One page of the release leg in `namespace` whose free records are `record` alone,
    the registry rows read from ClickHouse as under the ClickHouse authority."""

    async def page(org: str, ns: str, start: str) -> list[Removal]:
        return [record]

    result = hold_release.LegResult()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(source_store.pg, "enabled", lambda: False)
        patch.setattr(hold_release, "_free_page", page)
        await hold_release.run_namespace(
            "org-a", namespace, HeldSet({}, {}), start="0" * 64, pass_id="p", result=result
        )
    return result


async def _hold_release_source_row(client: _SettingsRecorder) -> None:
    """The row of the source a group of free records names, as the release leg reads it:
    one statement at sequential consistency. With no row a cause whose evaluators are
    each registered for one kind keeps its record, and nothing is written."""
    result = await _released_page("a", _free_record("store_deleted"))
    assert (result.kept, result.released, result.cancelled) == (1, 0, 0)
    assert _sent_with(client) == [("SELECT org, namespace, name, source_id, ", 1, 0)]


async def _hold_release_mirror_namespace(client: _SettingsRecorder) -> None:
    """The namespace a mirror serves, sent and then answered as `a`, and the source row
    read there for a record of `credential_revoked` in the mirror: two statements at
    sequential consistency. No evaluator answers here, so the record is kept and nothing
    is written."""
    mirror = "acl-0123456789abcdef01234567"
    owners_of = knowledge_mirrors.owners_of

    async def serves_a(keys: Any, **kw: Any) -> dict[tuple[str, str], str]:
        await owners_of(keys, **kw)
        return {("org-a", mirror): "a"}

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(knowledge_mirrors, "owners_of", serves_a)
        patch.setattr(hold_release, "evaluator_for", lambda src, cause: None)
        result = await _released_page(mirror, _free_record("credential_revoked"))
    assert (result.kept, result.released, result.cancelled) == (1, 0, 0)
    assert _sent_with(client) == [
        ("SELECT org, mirror, namespace FROM loom.", 1, 0),
        ("SELECT org, namespace, name, source_id, ", 1, 0),
    ]


async def _hold_release_evaluator_reads(client: _SettingsRecorder) -> None:
    """A read a group's evaluator makes, sent through `_judge`: the sync state the `slack`
    evaluator of `credential_revoked` reads for an active source of that kind, one
    statement at the sequential consistency the evaluator asks for. With no state row the
    record is cancelled, and `_judge` writes nothing."""
    src = KnowledgeSource("org-a", "a", "plans", "slack", "s1")
    record = _free_record("credential_revoked")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(source_store.pg, "enabled", lambda: False)
        judged = await hold_release._judge(
            src, "credential_revoked", [record], hold_release.LegResult()
        )
    assert judged == {"cancel": [record]}
    assert _sent_with(client) == [("SELECT state_key, state_value, detail FR", 1, 0)]


async def _hold_release_second_judgement(client: _SettingsRecorder) -> None:
    """The row of the source a group's records answered remove for privacy are judged by a
    second time, as the release leg reads it right before their removal: the statement of
    the first read again, at sequential consistency. With no row the evaluator of
    `credential_revoked` answers remove both times with no statement, and the removal is
    handed the record with a one-entry mapping keyed by the group's name and cause, no row
    as both reads answer."""
    handed: list[tuple[list[str], dict[tuple[str, str], Any]]] = []

    async def removal(
        org: str,
        namespace: str,
        records: Sequence[Removal],
        sources: Mapping[tuple[str, str], Any],
        held: HeldSet,
        pass_id: str,
        result: hold_release.LegResult,
    ) -> None:
        handed.append(([r.source_uri for r in records], dict(sources)))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(hold_release, "_remove_for_privacy", removal)
        result = await _released_page("a", _free_record("credential_revoked"))
    assert _sent_with(client) == [("SELECT org, namespace, name, source_id, ", 1, 0)] * 2
    assert handed == [(["doc://made-up/one"], {("plans", "credential_revoked"): None})]
    assert (result.kept, result.released, result.cancelled) == (0, 0, 0)


async def _hold_reads_of_a_deleting_path(client: _SettingsRecorder) -> None:
    """The reads of a namespace's legal holds a deleting path asks before it deletes or
    keeps (`server.knowledge.store.legal_holds`), whoever calls them: the ten statements
    labelled below. The registry rows are read from ClickHouse here, as under the
    ClickHouse authority."""
    mirror = "acl-0123456789abcdef01234567"
    record = client.query_all

    async def one_held_namespace(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        rows = await record(sql, params, settings, **kw)
        return [{"namespace": "team"}] if sql.startswith("SELECT DISTINCT namespace") else rows

    await _active_rows("org-a", mirror, ch=client)  # type: ignore[arg-type]
    await legal_holds.source_tags_of("org-a", "team", ["doc://a"], ch=client)  # type: ignore[arg-type]
    await _active_count("org-a", "team", ch=client)  # type: ignore[arg-type]
    await _active_namespaces("org-a", [mirror], ch=client)  # type: ignore[arg-type]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", one_held_namespace)
        held = await _active_namespaces("org-a", None, ch=client)  # type: ignore[arg-type]
        assert held == {"team", "team~derived"}
    await _waiting_erasure_of("org-a", ["team"], ["doc://a"], ch=client)  # type: ignore[arg-type]
    await legal_holds.held_params_of("org-a", [mirror], ch=client)  # type: ignore[arg-type]
    assert len(client.sent) == 10
    # The consistency each statement asks for itself, in the order sent.
    assert [sent.get("select_sequential_consistency") for _, sent in client.sent] == [
        None,  # active_rows: the mirror's registry row
        None,  # active_rows: the hold rows
        None,  # source_tags_of
        None,  # active_count
        None,  # active_namespaces of a mirror: its registry row
        None,  # active_namespaces of a mirror: the namespaces with a hold
        None,  # active_namespaces of the org: the namespaces with a hold
        None,  # active_namespaces of the org: their mirrors
        1,  # waiting_erasure_of
        None,  # held_params_of: the mirror's registry row
    ]


def _hold_on_a_source(namespace: str, source: str) -> dict[str, Any]:
    """The row of one active hold of `namespace` in `org-a` that names `source`."""
    at = datetime(2026, 1, 1)
    return {
        "org": "org-a",
        "namespace": namespace,
        "hold_no": 1,
        "state": "active",
        "reason": "",
        "targets": [("source", source, "")],
        "placed_by": "",
        "placed_at": at,
        "updated_by": "",
        "updated_at": at,
        "released_by": "",
        "released_at": None,
        "erased_at": None,
        "version": 1,
    }


async def _tombstone_hold_check(client: _SettingsRecorder) -> None:
    """The read under every write of a tombstone (`documents._refuse_held`), which calls
    the store's reads itself: the namespace's active holds, sent and then answered as one
    hold that names a source, and the head tags of the address written. Both statements
    read at sequential consistency."""
    hold = _hold_on_a_source("team", "api")

    async def one_hold(org: str, namespace: str, *, ch: Any = None) -> list[dict[str, Any]]:
        await _active_rows(org, namespace, ch=ch)
        return [hold]

    row = {"org": "org-a", "namespace": "team", "source_uri": "doc://a", "tags": []}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(legal_holds, "active_rows", one_hold)
        await documents._refuse_held([row])  # type: ignore[list-item]
    assert len(client.sent) == 2
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


async def _held_documents_by_address(client: _SettingsRecorder) -> None:
    """The read by address a source's pass asks beside a batch it rewrites or purges (the
    app's `legal_holds.held_documents`): the namespace's active holds, sent and then
    answered as one hold that names a source, and the head tags of the addresses asked.
    Both statements read at sequential consistency."""
    hold = _hold_on_a_source("a", "plans")

    async def one_hold(org: str, namespace: str, *, ch: Any = None) -> list[dict[str, Any]]:
        await _active_rows(org, namespace, ch=ch)
        return [hold]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(legal_holds, "active_rows", one_hold)
        assert await legal_holds_app.held_documents("org-a", "a", ["doc://made-up/one"]) == {}
    holds, tags = (sql for sql, _ in client.sent)
    assert holds.startswith("SELECT org, namespace, hold_no, state, reason, targets")
    assert tags.startswith("SELECT source_uri, arrayFilter(x -> startsWith(x, 'source:')")
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


async def _list_ties(client: _SettingsRecorder) -> None:
    """A list's verified ties, which decide whether a bot answers under a group's audience:
    the persons' accounts and the verified aliases at their addresses, the admission of an
    alias found, then the other verified emails of a handle found that was not asked."""
    record = client.query_all
    # ada's account, and bob's alias at the other address asked.
    keys = ("tie_key", "owner_email", "contact_email", "alias")
    listed = [
        ("ada@example.com", "ada", "ada@example.com", 0),
        ("bo@chat.example", "bob", "bo@chat.example", 1),
    ]
    found = iter([[dict(zip(keys, row, strict=True)) for row in listed]])

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        rows = await record(sql, params, settings, **kw)
        return next(found, rows)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        await aliases.verified_ties("acme", ["ada@example.com", "bo@chat.example"], ch=client)
    assert len(client.sent) == 3


async def _alias_holders(client: _SettingsRecorder) -> None:
    """The persons a list of addresses, and the addresses granted on a namespace, name as
    verified aliases, which fold the grants a reconciler reads before it grants again
    (`grants.resolve`): the verified aliases at the addresses, then the admission of an
    alias found."""
    record = client.query_all
    keys = ("tie_key", "owner_email", "contact_email", "alias")
    found = iter([[dict(zip(keys, ("bo@chat.example", "bob", "bo@chat.example", 1), strict=True))]])

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        rows = await record(sql, params, settings, **kw)
        return next(found, rows)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        await aliases.alias_holders(
            "acme", ["ada@example.com", "bo@chat.example"], granted_on=["docs"], ch=client
        )
    assert len(client.sent) == 2


async def _alias_removal_reread(client: _SettingsRecorder) -> None:
    """A retirement page's re-read of the directory aliases it picked, which keeps one
    changed since the pick, under the org's alias lease, stood in."""
    picked = alias_rows.AliasRow(
        "acme", "ada", "ada2@example.com", alias_rows.DIRECTORY, "verified", "", None, 1
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(alias_rows.leases, "cluster_lease", _held)
        await alias_rows.remove_unchanged("acme", [picked])
    assert len(client.sent) == 1


async def _org_deletion_count(client: _SettingsRecorder) -> None:
    """The count that closes an org's deletion once it reads zero."""
    record = Deletion(org="acme", stop_from=datetime(2026, 1, 1), d_s=0.0, step=org_delete.COUNT)

    async def saved(_record: Deletion) -> None:
        return None

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(org_delete.org_admins, "local", lambda: True)
        patch.setattr(org_delete.store, "save", saved)
        await org_delete._count(org_delete._Pass([record], 60, record.stop_from))
    assert record.step == org_delete.CLOSE


async def _org_batch_logs_count(client: _SettingsRecorder) -> None:
    """The same count under the Postgres authority of an org with content writers, whose
    batch logs it counts by the org's id in the content directory, outside the job's own
    decision reads as in them."""
    await org_scope.count_batch_logs({7: "acme"}, ch=client)  # type: ignore[arg-type]
    assert any("content_batch_logs" in sql for sql, _ in client.sent)


async def _catalog_walk(client: _SettingsRecorder) -> None:
    """The walk of a held namespace's catalog, which a namespace erasure's step and its
    census read beside a legal hold: one page of one original with no bytes row, so the
    walk also reads the namespace's holds and the originals the held heads name."""
    sha = "a" * 64

    async def page(org: str, namespace: str, after: str, limit: int, root: str) -> list[Any]:
        return [] if after else [steps_pg.CatalogRow(sha, "", False, datetime(2026, 1, 1))]

    async def no_bytes_row(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        client._record(sql, settings)
        return [{"sha": sha}] if sql == steps_memory._NO_BYTES_ROW else []

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(steps_pg, "catalog_page", page)
        patch.setattr(client, "query_all", no_bytes_row)
        walked = [
            rows
            async for _, rows in steps_memory.catalog_rows_without_bytes(
                "acme",
                ["held"],
                ch=client,  # type: ignore[arg-type]
            )
        ]
    assert [[row.sha for row in rows] for rows in walked] == [[sha]]
    assert len(client.sent) == 3  # the bytes rows, the holds, the held heads' originals


async def _byte_step(client: _SettingsRecorder) -> None:
    """The byte step of a user's erasure with no bucket and one original of the user's
    own: the read of the user's originals, the batch's re-read, the bucket count and the
    count before each of its three mutations, which decide the originals and the rows
    deleted. Each count reads 0, so no mutation is sent."""
    own = {"namespace": "docs", "sha": "a" * 64}

    async def own_original(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        client._record(sql, settings)
        return [own] if "FROM loom.blob_uploads" in sql else []

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pg, "enabled", lambda: False)
        patch.setattr(steps_memory.settings, "document_s3_bucket", "")
        patch.setattr(client, "query_all", own_original)
        await steps_memory.erase_blobs_by_user(
            "acme",
            "ana",
            ch=client,  # type: ignore[arg-type]
        )
    assert len(client.sent) == 6


async def _own_uploaded_originals(client: _SettingsRecorder) -> None:
    """Under the Postgres authority, the read of which originals of the user's upload
    records are still the user's alone, which decides the catalog rows deleted again: one
    batch, with nothing owed to another writer in Postgres."""
    own = ("docs", "a" * 64)

    async def uploaded_by(org: str, user_id: str) -> list[tuple[str, str]]:
        return [own]

    async def none_owed(org: str, user_id: str, pairs: list[Any]) -> set[tuple[str, str]]:
        return set()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pg, "enabled", lambda: True)
        patch.setattr(steps_pg, "uploaded_by", uploaded_by)
        patch.setattr(steps_memory, "_others_owed_originals", none_owed)
        await steps_memory.own_uploaded_originals(
            "acme",
            "ana",
            ch=client,  # type: ignore[arg-type]
        )
    assert len(client.sent) == 1
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


async def _provisioning_decision(client: _SettingsRecorder) -> None:
    """A name of a token of `acme` decided in `globex` on a cell that requires
    provisioning, as far as the link-time read, whose row refuses the token."""
    address = "ada@example.com"
    account = {"account_count": 1, "account_bytes": len(address), "accounts": [(address, 1)]}

    async def owners(sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        client._record(sql, None)
        return [{"owner": "ada", "oversized": 0}]

    async def one_row(sql: str, params: Any = None, **_: Any) -> dict[str, Any]:
        client._record(sql, None)
        return account  # the link-time read asks only whether a row came back

    async def unkept(key: tuple[Any, ...], read: Callable[[str], Awaitable[bool]]) -> bool:
        return await read(str(key[-1]))  # no memo: a kept answer sends no statement

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", owners)
        patch.setattr(client, "query_one", one_row)
        patch.setattr(scim_people, "requires_provisioning", lambda: True)
        patch.setattr(authz, "remembered", unkept)
        assert await scim_people.refuses_subject("ada", org="globex", home="acme", issued_at=0)
    assert "loom.sso_links" in client.sent[-1][0]


async def _receipt_marking(client: _SettingsRecorder) -> None:
    """The statements that decide which receipts an erasure marks before it deletes them:
    the receipt stream's start, the hours holding such receipts, each slice's insert of
    their markers and the check that finds none of them unmarked."""

    async def one(sql: str, params: Any = None, settings: Any = None, **_: Any) -> Any:
        client._record(sql, settings)  # the stream's start; no receipt unmarked
        return _Counts(applied_at=datetime(2026, 1, 1))

    async def hours(sql: str, params: Any = None, settings: Any = None, **_: Any) -> Any:
        client._record(sql, settings)
        return [_Counts(h=datetime(2026, 1, 1), n=1)]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_one", one)
        patch.setattr(client, "query_all", hours)
        await removal_markers.mark_erased(
            "loom.read_receipts",
            "org = {org:String}",
            {"org": "acme"},
            ch=client,  # type: ignore[arg-type]
        )
    assert client.sent[-2][0].startswith("INSERT INTO loom.audit_removal_markers")
    assert client.sent[-1][0].startswith("SELECT count() AS unmarked FROM loom.read_receipts")


async def _scim_deactivation(client: _SettingsRecorder) -> None:
    """The SCIM deactivation check of one address under the ClickHouse authority, whose
    row refuses the address."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(scim.pg, "enabled", lambda: False)
        assert await scim.any_deactivated(["ada@example.com"], org="acme")
    assert "loom.scim_users" in client.sent[-1][0]


async def _group_consents_covering(client: _SettingsRecorder) -> None:
    """The group consents of a person's groups and their opt-outs: read only for a person
    in some group, so the membership read answers one."""

    async def groups_of(org: str, principal: str) -> list[str]:
        return ["group:support-team"]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("server.auth.sharing.groups_of", groups_of)
        await consent.covering("acme", "ada", ["ada"], bot="helpdesk")


async def _erasure_recentre(client: _SettingsRecorder) -> None:
    """An erasure's reads of the clustered copies, as far as the clusters of the serving
    generation of `team` that hold a row of the user: the namespaces that hold one, the
    clusters a purge recorded, the `generation` row, the generation and those clusters
    (none, from the recording client)."""
    row, generation = vector_ivf_maintenance.generation_row, vector_centroids.read_generation

    @asynccontextmanager
    async def lease(org: str, ns: str, *, wait_s: float = 0.0) -> AsyncIterator[bool]:
        yield True

    async def serving(org: str, ns: str) -> tuple[int, dict[str, Any]]:
        await row(org, ns)
        return 2, {vector_ivf_maintenance.OF_MEMBERS: 2}

    async def held(*args: Any, **kw: Any) -> vector_centroids.Generation:
        await generation(*args, **kw)
        return vector_centroids.Generation(
            np.array([1], dtype=np.uint32), np.ones((1, 2), dtype=np.float32), {1: 3}
        )

    async def deleted(ns: str, model: str) -> int:
        return 0

    erased = CopyRows("user_id = {uid:String}", {"uid": "ada"})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(vector_ivf_maintenance, "clusters_lease", lease)
        patch.setattr(vector_ivf_maintenance, "generation_row", serving)
        patch.setattr(vector_centroids, "read_generation", held)
        patch.setattr(vector_centroids, "get_client", lambda: client)
        await vector_ivf_maintenance.recentre_and_delete("acme", erased, deleted)
        await vector_ivf_maintenance.recentre_and_delete(
            "acme", erased, deleted, models={"team": ["m1"]}
        )
    assert "groupUniqArray(cid)" in client.sent[-2][0]


async def _purge_record(client: _SettingsRecorder) -> None:
    """The reads of the clusters that hold a copy row a purge deletes, before and after
    the delete, which it records for their re-centre (none, from the recording client).
    Each reads with sequential consistency: a copy committed on another replica just
    before is seen."""
    where, params = "source_uri = {uri:String}", {"uri": "doc://acme/a"}

    async def delete() -> None:
        pass

    await vector_recentre.delete_recorded(
        "acme",
        "team",
        delete,
        where=where,
        params=params,
        ch=client,  # type: ignore[arg-type]
    )
    assert [sent.get("select_sequential_consistency") for _sql, sent in client.sent] == [1, 1]


async def _clustered_of(client: _SettingsRecorder) -> None:
    """The namespaces a user erasure re-centres though they may hold no row of the user:
    the builds of the org, of which `team` trains, the generations served, and of those
    the namespaces where the user wrote a document."""
    states = index_state.org_build_states

    async def building(*args: Any, **kw: Any) -> list[vi.IndexState]:
        await states(*args, **kw)
        return [
            vi.index_state(
                {"org": "acme", "namespace": "team", "method": vi.IVF, "build": vi.CLUSTERING}
            )
        ]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(index_state, "org_build_states", building)
        state = await saga_steps.vector_copy_state.cluster_state("acme")
        assert await saga_steps._clustered_of("acme", "ada", state) == ([], [])
    assert len(client.sent) == 3


async def _scim_addresses(client: _SettingsRecorder) -> None:
    """The provisioning users' addresses a mail source's personal-mailbox guard reads,
    under the ClickHouse authority."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(scim.pg, "enabled", lambda: False)
        await scim.addresses_held("acme", ["ada@example.com"])
    assert "arrayPushFront(addresses, email)" in client.sent[-1][0]


async def _disclosure_rights(client: _SettingsRecorder) -> None:
    """What a disclosure's preview and confirm read of an item, which decides whether the
    caller may publish it: the item's live mirror, its document, its source's registration
    and that source's disclosure option."""
    record = client.query_all
    sid = "1" * 8 + "-0000-4000-8000-" + "0" * 12
    item = LabelItem("acl-" + "a" * 24, f"https://docs.example.com/a#{sid}")
    answers: dict[str, dict[str, Any]] = {
        "FROM loom.knowledge_mirrors": {"org": "acme", "mirror": item.mirror, "namespace": "docs"},
        "FROM loom.documents": {
            "org": "acme",
            "namespace": item.mirror,
            "source_uri": item.source_uri,
            "tags": [f"source-id:{sid}"],
            "title": "Notes",
            "superseded_at": None,
        },
        "FROM loom.knowledge_sources": {"namespace": "docs", "name": "notes", "source_id": sid},
    }

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        rows = await record(sql, params, settings, **kw)
        return [row for marker, row in answers.items() if marker in sql] or rows

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        patch.setattr("server.core.pg.enabled", lambda: False)
        assert await item_check.disclosable("acme", [item], decision=True) == {item}
    # The mirror, the document, the registration and the controls (the recorded head of the
    # last names no table).
    assert len(client.sent) == 4 and "source_name" in client.sent[-1][0]


async def _unreadable_delete(client: _SettingsRecorder) -> None:
    """A delete of a row that reads for nobody (`memory.delete_unreadable`) by the person it
    is kept for: the head read, the read of the row's label set, and the read again of its
    label's items, which decide whether the row is there and may go. The item's mirror is
    no longer live, so the item has left Loom; the delete itself writes, and is stood in."""
    shadow = "docs~derived"
    head = {**_HEAD.model_dump(), "namespace": shadow, "label_set_id": 7}
    entries = ["docs#0", label_scope.kept_entry("ana")]
    answers: dict[str, Rows] = {
        "SELECT DISTINCT namespace, agent, user_id, session_id, memory_key": [head],
        "PREWHERE (org, namespace, agent, user_id, session_id, memory_key)": [head],
        "SELECT label_set_id, input_namespaces": [{"label_set_id": 7, "input_namespaces": entries}],
        "namespace IN {shadows:Array(String)}": [
            {
                "namespace": shadow,
                "label_set_id": 7,
                "input_namespaces": entries,
                "item_set_id": 101,
                "item_count": 1,
            }
        ],
        "FROM loom.label_item_sets": [
            {"item_set_id": 101, "items": [(_LABEL_ITEM.mirror, _LABEL_ITEM.source_uri)]}
        ],
    }
    read: list[str] = []
    deleted: list[str] = []

    async def delete_unread_row(row: Any) -> bool:
        deleted.append(str(row.memory_id))
        return True

    namespace_labels._shadow_sets.clear()
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(client, "query_all", _answering(client, answers, read))
            patch.setattr("server.core.pg.enabled", lambda: False)
            patch.setattr(items_gone.labels, "request_person", lambda: "ana")
            patch.setattr(items_gone.handlers, "delete_unread_row", delete_unread_row)
            done = await items_gone.handle_delete_unreadable(
                MemoryDeleteUnreadableInput(org="acme", namespace="docs", memory_id=_HEAD.memory_id)
            )
    finally:
        namespace_labels._shadow_sets.clear()
    assert done.deleted and deleted == [_HEAD.memory_id]
    # Through the item's mirror, the last read that decides.
    assert "loom.knowledge_mirrors" in read[-1], read


async def _restricted_rows(read: Callable[[], Awaitable[Any]]) -> None:
    """A read of the restricted or closed directory rows, which every restricted check
    stands on, with no snapshot kept: a fresh one answers with no statement."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(namespace_classification, "_cache", {})
        patch.setattr(namespace_classification, "_closed", {})
        await read()


async def _directory_rows(client: _SettingsRecorder) -> None:
    """The read of an org's namespace kinds and soft-deleted namespaces, with no snapshot
    kept: a short answer keeps a soft-deleted holder of a memory id, whose row an op
    addressed by the id alone then reads or writes."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(namespace_kinds, "_cache", {})
        assert await namespace_kinds.deleted("acme", fail_closed=True) == frozenset()


class _AddStopped(Exception):
    pass


async def _repo_add_registry_read(client: _SettingsRecorder) -> None:
    """The registry read an add of a repository makes under its claim, whose snapshot decides
    whether the repository is already indexed. The add is stopped at its next check."""

    @asynccontextmanager
    async def claim(org: str, namespace: str) -> AsyncIterator[None]:
        yield

    async def taken(org: str, namespace: str) -> bool:
        raise _AddStopped

    read = repo_registry.read_registry
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(repo_admin, "account_change", claim)
        patch.setattr(repo_admin, "_namespace_taken", taken)
        patch.setattr(repo_admin.reg, "read_registry", lambda: read(client))
        patch.setattr(repo_registry, "set_registry_repos", lambda *_: None)
        patch.setattr(repo_registry, "_LOADED_AT", repo_registry._LOADED_AT)
        patch.setattr(repo_registry.settings, "code_self_service_enabled", True)
        patch.setattr(repo_registry.pg, "enabled", lambda: False)
        patch.setattr(repo_admin.code_repos, "configured_repos", lambda: [])
        ada = principal(org="acme", subject="ada", service_account=False)
        with acting_as(ada), pytest.raises(_AddStopped):
            await repo_admin._register(
                org="acme",
                namespace="code-x",
                repo="o/x",
                git_remote="https://github.com/o/x",
                provider="github",
                branch="main",
                remote_head="abc",
                entry=repo_admin.EntryKeywords(
                    classification="standard",
                    join_policy="open",
                    github_token="",
                    path_prefixes=[],
                    exclude=[],
                ),
            )


async def _withheld_sources(client: _SettingsRecorder) -> None:
    """The withhold cards of a namespace and its native sources past their
    acknowledgement's deadline, which decide whether a native source's documents are left
    out of every read."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(catalog_store, "withholding_cards", _WITHHOLDING_CARDS)
        await copy_freshness._read_withholding("acme", ["team"], client)


async def _aggregate(client: _SettingsRecorder, read: Callable[[], Awaitable[Any]]) -> None:
    """A read of one aggregate with no GROUP BY, which ClickHouse answers with one row even
    when no row matches."""
    record = client.query_all

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        await record(sql, params, settings, **kw)
        return [_Counts()]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        await read()


async def _feed_retirement(client: _SettingsRecorder) -> None:
    """A tracker feed record's retirement: the check for rows before the cut-off, then one
    page, which reads the binding again, lists the items past retention, reads which of
    their copies a hold keeps, tombstones the rest, reads that each is a tombstone and
    deletes their rows. The controls and holds a page reads again are the deployment's."""
    every, one = client.query_all, client.query_one
    binding = {"source_namespace": "docs", "source_name": "notes", "source_id": "s1"}

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        rows = await every(sql, params, settings, **kw)
        expired = {"number": 4, "is_pr": 0, "updated_at": datetime(2020, 1, 1)}
        return [expired] if "GROUP BY number" in sql else rows

    async def query_one(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> dict[str, Any] | None:
        row = await one(sql, params, settings, **kw)
        if "AS now_ms" in sql:  # the record clock the tombstones' version reads
            return {"now_ms": 2, "prior_ms": 1}
        if "AS found" in sql:  # a row before the cut-off
            return {"found": 1}
        return binding if "FROM feed_retention" in sql else row

    @asynccontextmanager
    async def lease(name: str, **_: Any) -> AsyncIterator[Callable[[bool], None]]:
        yield lambda uncertain: None

    source = KnowledgeSource(org="acme", namespace="docs", name="notes", kind="mcp", source_id="s1")
    held = HeldSet({}, {"source-doc:s2:acme/widgets#1": (1,)})
    retention = tracker_feed.FeedRetention(source, datetime(2001, 1, 1, tzinfo=UTC), None)
    controls = Controls("s1", retention_days=365)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        patch.setattr(client, "query_one", query_one)
        patch.setattr(tracker_feed, "fenced", lease)
        patch.setattr(tracker_feed, "require_owner", AsyncMock(return_value=8))
        patch.setattr(tracker_feed.audit, "emit_strict", AsyncMock())
        patch.setattr(
            tracker_feed.source_controls, "controls_for_turn", AsyncMock(return_value=controls)
        )
        patch.setattr(tracker_feed.legal_holds, "held_set", AsyncMock(return_value=held))
        retired = await tracker_feed._retire(
            client,  # type: ignore[arg-type]
            tracker_feed._PROVIDERS["github"],
            "acme",
            "acme/widgets",
            "owner",
            "target",
            retention,
            resume_until=math.inf,
        )
    assert retired == 1
    assert [sql.split()[:3] for sql, _ in client.sent[-3:]] == [
        ["DELETE", "FROM", "feed_documents"],
        ["DELETE", "FROM", "feed_comments"],
        ["DELETE", "FROM", "feed_issues"],
    ]


_ITEM = source_retirements.Retirement("acme", "docs", "notes", "s1", "mcp", "docs")
_REVOCATION = revocation_queue.Revocation(
    "acme",
    "docs",
    "notes",
    "s1",
    "gdrive",
    ("docs",),
    "source-id:s1",
    "",
    "credential_revoked",
    datetime(2026, 4, 1, 9, 0, tzinfo=UTC),
    datetime(2026, 4, 1, 10, 0, tzinfo=UTC),
    "credential_revoked",
)
# A worker source, whose sync state says whether it read its upstream again.
_ASSIGNED = KnowledgeSource(
    "acme", "docs", "notes", "gdrive", "s1", credential_mode="worker", worker_subject="agent:w"
)
# A recording source, whose transcripts' removals take their summaries.
_CALLS = KnowledgeSource("acme", "docs", "calls", "recording", "s2")
# A stored meeting map with a turn of the suppression placeholder's shape.
_REMOVED_TURN = dataclasses.replace(
    section_map(kind="meeting", item_type="meeting_transcript", item_time=None),
    turns=(Turn(1, "", -1, None, None, None, 0, len(PLACEHOLDER), "", None),),
)
_SPEC = "a" * 64
_HANDLE = "lh_t5m2k0_" + "0" * 32
_REDUCTION = live_reduce.resolve(
    live_reduce.Plan(("status",), (live_reduce.Aggregate("count", None),), (), 1000),
    [("id", "UInt64"), ("status", "String")],
)
assert isinstance(_REDUCTION, live_reduce.Resolved)
_JOB = "ai_" + "0" * 24
_HEAD = MemoryRow(
    memory_id="22222222-2222-2222-2222-222222222222",
    org="acme",
    namespace="team",
    agent="a",
    user_id="-",
    session_id="-",
    memory_key="deploy_day",
    memory_type="semantic",
    value="Tuesday",
    version=1,
    expires_at=None,
    confidence=1.0,
    pinned=False,
    created_at=datetime(2026, 1, 1),
)


async def _deleted_item_retraction(client: _SettingsRecorder) -> None:
    """A deleted item's retraction: the reads of its live links, aliases and record,
    which choose what it tombstones."""
    gone = item_links_write.Entry(
        ItemRef("acme", "docs", "kb://acme/notes.md", 1),
        Writer(actor="ops@example.com", source_class=""),
    )
    await item_links_write._retract("acme", "docs", [gone], item_links_write.EVERY_ASSERTER)


async def _decision_purge_reads(client: _SettingsRecorder) -> None:
    """The decision purge's reads: the rows derived from a decision a provider's terms
    purge, the suggestions it deletes, a group's reads before its deletes (a busy fence
    stops it there), what its mutations take, the ids it skips that a row at another key
    holds, its residue check, by id too, a move's check of the change requests the store it
    moves the keys to lacks, the keys' rows under their other name, the versions there that
    state a text a version plan purges or scrubs, the page of the shadow's keys whose rows a
    purge of the namespace's name alone left there, the records of such a purge under the
    erasure cause, the authors of the rows the lineage worker's residue pass judges, and the
    keys and edges of an erasure's keep that pass deletes."""
    c: Any = client
    await decision_purge_store.identities_at("acme", "team", ["note:a"], ch=c)
    await decision_purge_store.suggestion_prints(
        "acme", "team", ["note:a"], [("agent-x", "u1", "s1", "note:b")], ch=c
    )
    await decision_purge_store.mutations_due(
        "acme", "team", {("agent-x", "u1", "s1", "note:a"): {"m1"}}, ch=c
    )

    @asynccontextmanager
    async def busy(names: list[str], **_: Any) -> AsyncIterator[Any]:
        raise lease_writes.FenceUnavailableError("busy", kind="busy")
        yield

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(lease_writes, "fenced_many", busy)
        group = await decision_purge._purge_group(
            "acme",
            "team",
            ("agent-x", "u1", "s1"),
            ["note:a"],
            derived=True,
            vectors="window",
            due_by=None,
        )
    assert group == []
    await decision_purge_store.residue("acme", "team", ["note:a"], {"note:a": {"m1"}}, ch=c)
    await decision_purge_store.residue(
        "acme", "team", ["note:a"], {"note:a": {"m1"}}, by_id=True, ch=c
    )
    await decision_purge_store.ids_at_other_keys("acme", "team", ["note:a"], {"m1"}, ch=c)
    await change_request_store.not_held_in(
        "acme", "team-items", "team", ["m1"], since={"m1": 1}, ch=c
    )
    # The rows of the keys' other name, where a labelled write stored a decision, which
    # the purge and the cascade read.
    await decision_purge.heads_under_other_name([("acme", "team", "agent-x", "u1", "s1", "k")])
    # What a whole delete takes from the history of a row a person keeps there, read from
    # what only its purge deletes: the decision's records, any status, and its memory
    # versions under the namespace's name.
    await decision_purge.stated_by_key("acme", ("team", "agent-x", "u1", "s1", "k"))
    # The versions stating a text a version plan purges there, or that of a memory
    # version it scrubs under the namespace's name, which the redaction reads again to
    # tell whether it landed; and those stating a text the extractor wrote under either
    # name, which the lineage worker's residue pass redacts from the history of a row it
    # keeps, in the shadow and, for a row living on, under the namespace's name; and every
    # version in the shadow, which the pass redacts from the history of a key a speaker
    # erasure took whole whose row living on it keeps.
    await decision_purge_store.versions_stating(
        "acme",
        ("team~derived", "agent-x", "u1", "s1", "k"),
        ["sha-a"],
        scrubbed=[2],
        scrubbed_in="team",
        keeping=["sha-b"],
        ch=c,
    )
    await decision_purge_store.versions_stating(
        "acme",
        ("team~derived", "agent-x", "u1", "s1", "k"),
        [],
        keeping=["sha-b"],
        written_by=["worker:knowledge-source-sync"],
        ch=c,
    )
    await decision_purge_store.versions_stating(
        "acme", ("team~derived", "agent-x", "u1", "s1", "k"), [], every_through=7, ch=c
    )
    await decision_purge.stating_under_own_name(
        "acme",
        ("team", "agent-x", "u1", "s1", "k"),
        keeping=["sha-b"],
        written_by=["worker:knowledge-source-sync"],
    )
    # The page of the shadow's keys the lineage worker reads, and the page's edges, whose
    # residue a purge of the namespace's name alone left there.
    await decision_sources.shadow_keys("acme", "team", 10, after="k", ch=c)
    await decision_sources.shadow_edges("acme", "team", ["k1"], ch=c)
    # The keys of the page's range whose edges an erasure's keep marked, whose `deleted`
    # edges the pass deletes once no row of the key is left under either name, and those
    # edges, read, deleted at their read versions and read back at sequential consistency.
    await decision_sources.erasure_marks("acme", "team", 10, after="k", ch=c)
    await decision_sources.erasure_marks("acme", "team", 10, after="k", upto="m", ch=c)
    before = len(client.sent)
    deleted = dataclasses.replace(
        _EDGE,
        key=("team", "agent-x", "u1", "s1", "k"),
        source_uri="",
        state="deleted",
        cause="erasure",
        kept_by="pinned",
    )
    async with _reads_answer(client, [decision_sources._row(deleted, 4) | {"changed_at": None}]):
        await decision_purge.erase_edges("acme", [deleted.key])
    erased = client.sent[before:]
    assert [sql.split()[0] for sql, _ in erased] == ["SELECT", "DELETE", "SELECT"]
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in erased)
    # The rows under the namespace's name of the keys whose head in the shadow is a move's
    # tombstone: whether the memory lives on there, and after a purge, whether it went.
    await decision_residue._heads_here("acme", "team", ["k1"])
    # The records of a purge under the erasure cause of a page's keys with no edge: the
    # cascade's audit of it, the versions a person wrote there and, for a row living on, the
    # history under the namespace's name, both read at sequential consistency (the wait for
    # publication before them can publish a person's older version just before, and that
    # row is read so under ClickHouse), the memory retention window there, which decides
    # whether such a row is judged, and a completed speaker erasure's ledger row, decision
    # items and decisions step's start, and its wait rows' decision keys.
    await decision_sources.erasure_purges_audited("acme", "team", ["m1"], 0, ch=c)
    before = len(client.sent)
    await decision_sources.written_by_people("acme", "team", ["k1"], ch=c)
    await decision_sources.histories_here("acme", "team", ["k1"], ch=c)
    people = client.sent[before:]
    assert len(people) == 2
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in people)
    before = len(client.sent)
    await decision_residue._aged_out("acme", "team", {})
    assert client.sent[before:]
    # The authors of the texts of the served rows the pass judges, which decide whether a
    # row is kept: for a row living on, under the shadow, then under the namespace's name,
    # both at sequential consistency, as the wait for publication may have just published
    # a person's older version.
    before = len(client.sent)
    await decision_residue._authors("acme", "team", {"deploy_day": _HEAD}, ("deploy_day",))
    authors = client.sent[before:]
    assert len(authors) == 2
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in authors)
    await ledger.speaker_erasures("acme", ch=c)
    await ledger.decisions_started("acme", ["00000000-0000-0000-0000-0000000000e1"], ch=c)
    await hold_waits.speaker_decision_keys("acme", ["[]"], ch=c)
    await speaker_items.recorded_decisions(
        "acme", ["00000000-0000-0000-0000-0000000000e1"], "team", ["[]"], ch=c
    )


async def _decision_move_reads(client: _SettingsRecorder) -> None:
    """What decides which decisions a source's switch moves or retires and what a move
    copies or removes: the keys a source's documents hold edges to, their heads and edges,
    whether a kept decision's documents have a copy in the mirror or the collection, a key
    with no row at the source and no copy at the target, the keys whose copy landed, the
    copies a stopped move left, by their rows and their edges, the key's memory versions,
    every keyed copy's count, over a landed copy and where a redaction there blanked code
    links' suggestions too, the count of the change requests a move carries once its purge
    found the target lacks them, the read of the source's redactions before a removal
    carries one back, what a redaction of a copy in the target removed there (its versions,
    the source's records, the target's records of those it could have taken, read where a
    purge of records deletes first, and the target's code links), the records a copy reads
    at both ends, and what judges a row the purge finds under the source's derived
    shadow."""
    m = decision_moves
    stores = {"from_store": "team-items", "to_store": "team"}
    record_id = "00000000-0000-4000-8000-00000000000b"
    source_id = "00000000-0000-4000-8000-00000000000c"
    docs = m._docs("team-items", "notes", source_id)
    assert await m.dry_run("acme", "team-items", "notes", source_id=source_id) == m.MoveCounts()
    assert await m._judge("acme", docs, ["k"]) == {}
    assert await m._finish_gone("acme", ["k"], **stores, renamed={}, until=0.0) == {"k": "gone"}
    head: Any = SimpleNamespace(memory_key="k", memory_id="00000000-0000-4000-8000-00000000000a")
    # A decision a person stands behind, its item's copy read in the mirror and where the
    # switch sends it.
    edge: Any = SimpleNamespace(source_uri=f"page-1#{source_id}")
    pinned = {"k": m._Judged(head, [edge], "pinned", [edge])}
    assert await m._carried("acme", docs, pinned, sent_to="team") == ({}, set())
    assert (
        await m._strays("acme", {"k": str(head.memory_id)}, **stores, renamed={}) == m._CopyLeft()
    )
    assert await m._versions_to_copy("acme", head, **stores, to_key="k") == m._Versions(
        [], 0, {str(head.memory_id)}, [], frozenset()
    )
    mid = str(head.memory_id)

    @asynccontextmanager
    async def open_fence(names: list[str], **_: Any) -> AsyncIterator[Any]:
        yield lambda _: None

    async def unraised(*_: Any, **__: Any) -> None:
        return None

    # The fence a carry draws its stamp in admits it, and the stamps are raised in the
    # control state, which `test_decision_moves.py` checks.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(lease_writes, "fenced_many", open_fence)
        patch.setattr(m, "_raise_stamps", unraised)
        await m._copy_keyed("acme", "k", [mid], **stores, to_key="k", scope="", stamp=1)
        await m._copy_keyed(
            "acme", "k", [mid], **stores, to_key="k", scope="", stamp=1, landed=1, suggested=[]
        )
        stamps = m._Stamps.held("team-items", {mid: m._Stamp(1)}, {"k": mid})
        carried = await m._carry_asks("acme", {"k": [mid]}, **stores, renamed={}, stamps=stamps)
        back = await m._carry_asks(
            "acme",
            {"k": [mid]},
            from_store="team",
            to_store="team-items",
            renamed={},
            stamps=stamps,
        )
    assert carried == back == {"k"}
    # The row a move's purge finds under the source's derived shadow, and for a served one
    # the edges and the author of its content that tell whether a person stands behind it.
    there: Any = SimpleNamespace(
        memory_key="k",
        memory_id=str(head.memory_id),
        namespace="team-items~derived",
        version=3,
        tombstoned_at=None,
        status="active",
        pinned=False,
        verified_by="",
        verified_sha256="",
        tags=[],
        content_sha256="sha-a",
    )

    async def under_other_name(idents: list[Any]) -> dict[Any, Any]:
        return {i: there for i in idents}

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(decision_purge, "rows_under_other_name", under_other_name)
        # No author read: the frozen rule is never guessed, so the row stays.
        assert await m._apart("acme", "team-items", ["k"]) == m._Apart(
            {"k": 3}, {"k": there}, {"k": AUTHOR_UNREAD}
        )

    async def scrubbed(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        """A target whose one version a redaction scrubbed."""
        await _SettingsRecorder.query_all(client, sql, params, settings)
        red = "redacted_at IS NOT NULL AS red" in sql
        return [{"version": 1, "sha": "a" * 64, "tomb": 0, "red": 1}] if red else []

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", scrubbed)
        versions = m._Versions([], 0, {mid}, [], frozenset())
        found = await m._target_redacted("acme", head, head, versions, **stores, to_key="k")
        assert found.scrubbed
        landed = await m._records_redacted("acme", {"k": "k"}, {"k": [mid]}, {"k"}, **stores)
        assert landed == set()
        # The target's records of those the redaction could have taken, read where a purge
        # of records deletes first.
        assert await records.records_held("acme", "team", "k", [record_id]) == set()

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        await _SettingsRecorder.query_all(client, sql, params, settings)
        return [{"rid": record_id}] if "SELECT DISTINCT toString(record_id)" in sql else []

    async def schema(org: str, namespace: str, name: str) -> tuple[str, list, dict, str]:
        return "schema-1", [], {}, ""

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        patch.setattr(records, "_active_schema", schema)
        copied = await records.copy_records(
            "acme",
            "k",
            from_namespace="team-items",
            to_namespace="team",
            to_key="k",
            set_keys=m.WIDENED,
        )
    assert copied == 0
    # The target's records and the source's were both read: the copy passed its first read.
    sent = [sql for sql, _ in client.sent]
    assert any("AS rid, version FROM loom.memory_records" in sql for sql in sent), sent
    assert any("toString(status) AS state FROM loom.memory_records" in sql for sql in sent), sent


async def _orphaned_decisions(client: _SettingsRecorder) -> None:
    """A collection's orphaned decisions, counted for its admins' worklist entry, read to
    the first one for a count-only read, listed by id for the purge, and the purge's read
    of its keys again under the same predicate, then its two reads of their edges, which
    choose the edges it marks and what it answers queued. The predicate answers one
    orphaned decision, so the edge reads run."""

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        await _SettingsRecorder.query_all(client, sql, params, settings)
        orphaned = "AS r INNER JOIN" in " ".join(sql.split())
        return [{"memory_id": "m1", "memory_key": "decision:a"}] if orphaned else []

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        patch.setattr(decision_mirror, "item_mirror", AsyncMock(return_value="acl-m"))
        patch.setattr(decision_orphans.namespace_write_marks, "touch", lambda *_, **__: None)
        await decision_orphans.count("acme", "team")
        await decision_orphans.any_orphaned("acme", "team")
        await decision_orphans.ids("acme", "team")
        await decision_orphans.mark("acme", "acl-m", ["decision:a"])
    assert len(client.sent) == 6, client.sent


async def _decision_narrowing_reads(client: _SettingsRecorder) -> None:
    """What decides whether a narrowing waits for a source's decisions and what a split
    copies or leaves: whether a decision holds an edge from the source's documents, a
    writer's own edit, read from the key's memory versions and its records in any state,
    the records at a mirror key a copy waits on, what each memory version of a mirror key
    cites, which tells a mining's records there from a copy's, the mirror's keys a
    stopped move of the decision whole left its ids at, which the run removes, and the
    mirror's decision a part is copied into, by its served head and its edges."""
    n = decision_narrowing
    assert not await n._supported("acme", "team", "notes")
    change = n._Change("acme", "team", "team-items", "notes", "s1", "narrowed:s1:t")
    plan = SplitPlan((), (Part("page-1", ("r1",), ()),), keeper=None)
    read = n._Read("k", _HEAD, [], [], frozenset(), plan)
    # No record states the head's text: it reads as an edit.
    assert await n._edits(change, read) == (True, False)
    # Nor at the mirror's key a copy waits on, where a pending send would.
    assert await n._stated_unlanded(change, n._Target("k", [], _HEAD, {})) == set()
    # Nor any version at a mirror key whose records a mining may have written.
    copy = KindRecord("k", EXTRACTOR_WRITER, "c1", json.dumps({"outcome": "x"}), naive_utc_now())
    assert await n._cited(change, n._Target("k", [copy], _HEAD, {}), [copy]) == ()
    own = n._Own({"00000000-0000-4000-8000-00000000000a"}, {"00000000-0000-4000-8000-00000000000b"})
    assert await n._keys_moved_to(change, own) == set()
    assert await n._served_head("acme", ("team-items", *EXTRACTOR_WRITER, "k")) is None

    async def recorded(org: str, key: str, scope: Any) -> tuple[str, None]:
        return key, None

    async def served(org: str, key: Any) -> MemoryRow:
        return _HEAD

    async def no_records(*_a: Any) -> dict[str, Any]:
        return {}

    with pytest.MonkeyPatch.context() as patch:
        # The mirror's head served, so its edges are read; its key and its records are
        # read by the write path's own reads.
        patch.setattr(n, "recorded_key", recorded)
        patch.setattr(n, "_served_head", served)
        patch.setattr(n, "_records", no_records)
        target = await n._target(change, read, plan.parts[0], [], set())
    assert (target.head, target.edges) == (_HEAD, {})


async def _code_orphan_reads(client: _SettingsRecorder) -> None:
    """The orphan sweeps: the paths whose facet, contract or registration rows outlived
    their file, the live rows of the one found, and the files past the size cap that still
    hold a chunk or symbol."""

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        await _SettingsRecorder.query_all(client, sql, params, settings)
        return [{"path": "gone.py"}] if "GROUP BY path" in sql else []

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        repo = CodeRepo()
        tables = (*orphans.FACET_TABLES, "code_registrations")
        await orphans.retire_orphan_rows(repo, "acme", "code-app", tables, limit=10)
        await orphans.oversize_leftovers(repo, "acme", "code-app", model="m", limit=10)
    # The recorder keeps each statement's first 120 characters.
    statements = " ".join(sql for sql, _ in client.sent)
    for read in (
        "FROM loom.code_test_facets FINAL",
        "FROM loom.code_contract_facets FINAL",
        "FROM loom.code_registrations FINAL",
        "FROM loom.code_chunks FINAL",
    ):
        assert read in statements, read
    assert len(client.sent) == 3 * 2 + 1  # each table's orphan read and live rows, one more


async def _decision_sample_rows(client: _SettingsRecorder) -> None:
    """Whether a decision sample lists a precision item, or releases a claim on it: the
    read of the sampled rows by id, which locates their keys and reads those keys' heads."""
    read = client.query_all
    located = {
        "namespace": "policies",
        "agent": "loom-decisions",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "k",
    }

    async def rows(sql: str, params: Any = None, **kwargs: Any) -> list[dict[str, Any]]:
        await read(sql, params, **kwargs)
        return [located] if "SELECT DISTINCT namespace, agent" in sql else []

    mid = "00000000-0000-0000-0000-000000000001"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", rows)
        served = await decision_sample.served_decisions("acme", "policies", [("decision:k", mid)])
    assert served == set()
    assert len(client.sent) == 2, client.sent


async def _per_item_review_reads(client: _SettingsRecorder) -> None:
    """Who reviews a per-item decision: the active records that name the item each
    decision governs from, and that item's recorded participants, read for a caller who
    does not write the collection."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("server.core.pg.enabled", lambda: False)
        records = await decision_review_rights.records_by_id(
            "acme", "acl-mirror", {"m-1": ("decision:k", "worker:extractor")}
        )
        reviewing, _ = await decision_review_rights.reviewers(
            "acme",
            "acl-mirror",
            {"m-1": "chat://general/1"},
            writes=False,
            spellings=("ada@example.com",),
            keys=(),
            judge=False,
        )
    assert (records, reviewing) == ({}, frozenset())
    # The records, then the participants.
    assert len(client.sent) == 2 and "record_json" in client.sent[0][0], client.sent


async def _decision_sample_admitted_documents(client: _SettingsRecorder) -> None:
    """Whether a decision sample lists a document item, or releases a claim on it: the
    copy-freshness read and the document admission read (`decision_strata.admitted`)."""
    item = {
        "item_id": "i1",
        "item_kind": "labelling",
        "per_item": False,
        "item_namespace": "policies",
        "source_uri": "source-doc:s1:https://wiki.example.com/a",
        "memory_key": "",
        "memory_id": "",
    }
    mirror = dict(
        item, item_id="i2", per_item=True, item_namespace="acl-mirror", source_uri="doc://sample#s1"
    )
    plan = ReadPlan("acme", _bindings=(("acl-mirror", "s1", "policies"),), marked=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("server.core.pg.enabled", lambda: False)
        patch.setattr(source_access, "prepare", AsyncMock(return_value=plan))
        admitted = await decision_strata.admitted("acme", "policies", [item, mirror])
    assert admitted == set()
    assert any("access_json" in sql for sql, _ in client.sent), client.sent
    assert any("FROM loom.documents FINAL" in sql for sql, _ in client.sent), client.sent


async def _derived_purge_reads(client: _SettingsRecorder) -> None:
    """The reads that decide which rows a provider's terms purge with a decision and how:
    the edges into its key, a derived decision's own terms marks, the edges a wait between
    decisions is traced along, whether a promoted row is live to be demoted, and whether a
    derived memory head is live to be tombstoned."""
    acts = decision_cascade_acts
    c: Any = client
    await shared_repo.promotion_heads("acme", "team", ["note:s"], ch=c)
    head: Any = SimpleNamespace(created_at=datetime(2026, 12, 1, tzinfo=UTC))
    batch = acts.Batch(
        "acme", "team", "p1", {"decision:k": head}, {}, lambda ref: True, {}, Counter()
    )
    due = datetime(2026, 12, 2, tzinfo=UTC)
    assert await acts.purge_derived_of(
        batch, ["decision:k"], cause="rolling_expired", due_by=due, purging=()
    ) == {"decision:k"}
    assert await acts._terms_marked(batch, ["decision:e"]) == set()
    assert await acts._waiting_on(batch, {"decision:e"}, ["decision:k"]) == set()
    row = ("acme", "team", "agent-x", "-", "-", "note:x")
    assert await acts._leave_reads(batch, [row], {}, "rolling_expired") == ([row], set())


async def _mirror_owner_of_a_classed_read(client: _SettingsRecorder) -> None:
    """The owner of a mirror a classed read touches, whose declarations mask its copies,
    under the ClickHouse authority."""
    from server.knowledge.app import field_masking

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(field_masking.mirrors.pg, "enabled", lambda: False)
        await field_masking._declaring("acme", {"acl-" + "d" * 24})


async def _grant_class_carry(client: _SettingsRecorder) -> None:
    """The read of a grant's field classes that a write omitting them carries over, under
    the ClickHouse authority."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(grants_store.pg, "enabled", lambda: False)
        await grants_store._live_classes("acme", [("docs", "ada")], ch=client)  # type: ignore[arg-type]


_FINDING_HEAD = {
    "namespace": "eng",
    "schema_name": "finding",
    "memory_key": "k1",
    "rid": "00000000-0000-0000-0000-0000000000f2",
    "identity_agent": "bot",
    "user_id": "-",
    "session_id": "-",
    "record_json": '{"item": "issue://example/app/2"}',
}
_FINDING_LINK = '{"address_field":"item","relation":"suspected_cause","title_field":""}'


async def _finding_relations(org: str, namespace: str) -> relations.RelationIndex:
    return relations.index([RelationDef("suspected_cause", to_types=("item:record",))])


async def _links_open() -> bool:
    return True


@asynccontextmanager
async def _held(name: str, **_: Any) -> AsyncIterator[bool]:
    yield True


async def _finding_writer(client: _SettingsRecorder, write: Callable[[], Awaitable[Any]]) -> None:
    """One of a finding's two writers under its lease, the lease and the registry stood
    in: the record's head read, which `_FINDING_HEAD` answers, and the owner's live links,
    which decide what it asserts and retracts."""
    record = client.query_all
    read: set[str] = set()

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        rows = await record(sql, params, settings, **kw)
        if "FROM loom.memory_records" in sql:
            read.add("head")
            return [_FINDING_HEAD]
        if f"FROM {item_links.LINK_TABLE} " in sql:
            read.add("links")
        return rows

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        patch.setattr("server.core.pg.enabled", lambda: False)
        patch.setattr(findings.leases, "holding", _held)
        patch.setattr(findings, "load_relations", _finding_relations)
        patch.setattr(item_links_write, "load_relations", _finding_relations)
        patch.setattr(item_links_write, "links_open", _links_open)
        await write()
    assert read == {"head", "links"}


async def _finding_record_written(client: _SettingsRecorder) -> None:
    """A record write's finding, asserted while its record is the key's newest."""

    async def write() -> None:
        inp = MemoryRecordWriteInput(
            org="acme",
            namespace="eng",
            schema_name="finding",
            memory_key="k1",
            fields={"item": RecordFieldInput(value="issue://example/app/2")},
            agent="bot",
        )
        finding = await findings.prepare(inp, _FINDING_LINK, "k1")
        assert finding is not None
        assert await findings.record_written(finding, record_id=_FINDING_HEAD["rid"])

    await _finding_writer(client, write)


async def _finding_confirmation(client: _SettingsRecorder) -> None:
    """A person's confirmation of a finding, from the record read before the lease, which
    answers a hidden record, through the reads under it; the schema read before them only
    refuses early, so it is stood in."""

    async def schema(org: str, namespace: str, name: str) -> dict[str, Any]:
        return {"name": name, "status": "active", "link_json": _FINDING_LINK}

    async def write() -> None:
        body = KnowledgeLinksConfirmInput(
            org="acme",
            namespace="eng",
            finding="record:eng/finding/k1",
            from_address="issue://example/app/2",
        )
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(findings.document_rules, "require_person", lambda act: None)
            patch.setattr(findings.memory_records, "schema_row", schema)
            patch.setattr(findings, "writer_actor", lambda: "human:ana@example.com")
            assert (await findings.handle_knowledge_links_confirm(body)).written

    await _finding_writer(client, write)


async def _lineage_erase(client: _SettingsRecorder) -> None:
    """A decision's lineage erase: the read of its lineage rows, live and tombstoned,
    which chooses the keys it deletes."""

    async def opened() -> bool:
        return True

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(item_links_write, "links_open", opened)
        await item_links_write.assert_lineage_links(
            ItemRef("acme", "team", decision_address("team", "deploy_day"), 0),
            (),
            writer=Writer(actor="ops@example.com", source_class="derived"),
            erase=True,
        )


async def _lineage_set(client: _SettingsRecorder) -> None:
    """A mined decision's lineage link set, the gates open: the head read under its lease
    and the door's reads for a key with no row, which choose what the set erases, and the
    reads of a served row's set (its edges, versions and scope links), which choose what
    it keeps."""
    row = SimpleNamespace(
        org="acme",
        namespace=_DECISION[0],
        agent=_DECISION[1],
        user_id="-",
        session_id="-",
        memory_key=_DECISION[4],
        memory_id="00000000-0000-0000-0000-0000000000d1",
        status="active",
        tombstoned_at=None,
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("server.core.pg.enabled", lambda: False)
        patch.setattr(decision_gates, "links_ready", _links_open)
        patch.setattr(item_links_write, "links_open", _links_open)
        assert await decision_lineage_links.assert_set("acme", _DECISION[0], _DECISION[4])
        await decision_lineage_links.link_set("acme", row)  # type: ignore[arg-type]


async def _unlinked(client: _SettingsRecorder) -> None:
    """Which decisions a mined document states run no `decided_in` from it yet, which a
    run compares with its link scopes again."""
    await decision_lineage_links.unlinked("acme", _DECISION[0], {_DECISION[4]: _EDGE})


async def _link_scopes(client: _SettingsRecorder) -> None:
    """The namespaces a collection's mining links its decisions into."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("server.core.pg.enabled", lambda: False)
        await decision_lineage_write.link_scopes("acme", scope_of(_DECISION[0]))


_LABEL_ITEM = LabelItem("acl-" + "a" * 24, "https://docs.example.com/a")

# A mined decision of the extractor, a live edge of it citing a document, and a document
# placing a candidate onto it.
_DECISION = ("team", "loom-decisions", "-", "-", "decision:" + "a" * 32)
_EDGE = LineageEdge(
    org="acme",
    key=_DECISION,
    doc_namespace="docs",
    source_uri="design/retries.md",
    memory_id="00000000-0000-0000-0000-0000000000d1",
    section="",
    doc_revision=1,
    origin="document",
    item_type="",
    item_time=None,
    quotes=(),
    outcome_quote_sha256="",
    check_flags=(),
    state="live",
    cause="",
    kept_by="",
    pass_id="",
)
_PLACING = decision_lineage_write.PlaceContext(
    org="acme",
    scope=scope_of("team"),
    doc_namespace="docs",
    source_uri="design/retries.md",
    section="",
    doc_revision=1,
    doc_metadata={},
    doc_user_id="-",
    item_time=None,
    texts=(),
    cited=(),
    classify=None,
    widened=True,
)


async def _emptied_decision_vectors(client: _SettingsRecorder) -> None:
    """The head read of an emptied decision, then the listing of the vectors it retires."""
    head = {**_HEAD.model_dump(), "memory_id": "m1", "memory_key": _DECISION[4], "value": '""'}
    one = client.query_one

    async def query_one(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> dict[str, Any]:
        await one(sql, params, settings, **kw)
        return head

    client.query_one = query_one  # type: ignore[method-assign,assignment]
    await decision_current._retire_emptied("acme", "team", _DECISION[4])
    assert len(client.sent) > 1, "the head read alone: no vector was listed"


async def _placement_target(client: _SettingsRecorder) -> None:
    """A placement's read of its target again under the decision's lease: the writer read
    answers the extractor, the head read the row the search found and the record read the
    extractor's active record, so it sends every statement, through its read of the edges."""
    writer = dict(zip(("identity_agent", "user_id", "session_id"), EXTRACTOR_WRITER, strict=True))
    at = datetime(2026, 1, 1, tzinfo=UTC)
    stored = {**writer, "record_json": "{}", "created_at": at, "source_class": ""}
    head = {**_HEAD.model_dump(), "memory_id": "m1", "memory_key": _DECISION[4]}
    record = {
        **stored,
        "memory_key": _DECISION[4],
        "rid": "00000000-0000-0000-0000-0000000000d2",
        "valid_at": None,
        "version": 1,
        "proposed": False,
    }
    one = client.query_one

    async def query_one(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> dict[str, Any]:
        await one(sql, params, settings, **kw)
        return record if "FROM loom.memory_records" in sql else head

    hit = decision_lineage_write._Found(_DECISION[4], "m1", "", "", 1.0, _HEAD)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_one", query_one)
        patch.setattr(client, "query_all", _answering(client, {"AS proposed": [record]}, []))
        assert await decision_lineage_write._reread(_PLACING, hit, ()) is not None


async def _requests_naming(client: _SettingsRecorder) -> None:
    """The open publication requests naming a holder, read when its count is above 0:
    which kept versions its reads admit (`namespace_labels.open_requests_for`)."""

    async def counted(org: str, subject: str) -> int:
        return 1

    async def spellings(org: str, subject: str) -> list[str]:
        return [subject]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(namespace_labels, "open_request_count", counted)
        patch.setattr(namespace_labels, "_spellings", spellings)
        await namespace_labels.open_requests_for("acme", "h@acme.example")


async def _reader_check(client: _SettingsRecorder) -> None:
    """A per-item write's check of a target's readers against its items' lists, past the
    evidence that does not depend on the reader: the batched read of the lists' owners
    (`reader_identity.resolve_readers`) and the one read of the groups the lists name
    (`source_access.named_group_members`), which decide whether the write is stored for
    every reader."""
    access = AccessList(owner="ada@example.com", groups=("eng@example.com",))

    async def evidence(org: str, items: Any, *, every: bool) -> Any:
        assert every
        return [(access, (_LABEL_ITEM.mirror, "s1"))], {}

    reader = ReaderIdentity("bo@example.com", frozenset({"bo@example.com"}), frozenset())
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(item_check, "_evidence", evidence)
        got = await item_check.check_for_readers(
            "acme", [_LABEL_ITEM], ["bo@example.com"], identities={"bo@example.com": reader}
        )
    assert got is not None and len(client.sent) == 2, client.sent


async def _text_write_settle(
    client: _SettingsRecorder, listing: unconfirmed.Listing | None
) -> None:
    """A failed text write's settle, on the deployment `listing` names (None: one server),
    which reads whether the write's row landed: on every replica the cluster lists on a
    self-hosted replicated one (`live_versions_on_replicas`)."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(knowledge_writes, "get_client", lambda: client)
        patch.setattr(unconfirmed, "_listing", listing)
        await knowledge_writes.RowSent(attempts=ch.WriteAttempts(started=1)).unlanded(
            "acme", "team", [("docs/a.md", 5)], RuntimeError(), 0.0
        )


async def _source_cover(client: _SettingsRecorder) -> None:
    """A connected turn's covering decisions, each of which may retire a person's only
    readable copy (`source_covering.Cover`): the org's sources that may hold the tenant,
    the owner's role on each one's namespace and their spellings, the per-item source's
    mirror and listing, and the central copies' rows. The registry read answers a
    collection-wide and a per-item central source and the grant read a viewer, so every
    read is sent."""
    from server.knowledge.app import source_covering
    from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource, mirror_uri
    from server.knowledge.store import sources as source_store

    tenant = "linear:org-1"
    centrals = [
        KnowledgeSource("acme", "eng", "wiki", "linear", "s-wide", tenant_key=tenant),
        KnowledgeSource(
            "acme",
            "support",
            "tickets",
            "linear",
            "s-item",
            access=MIRRORED_ACCESS,
            tenant_key=tenant,
        ),
    ]
    person = KnowledgeSource(
        "acme",
        "ada",
        "issues",
        "linear",
        "s-ada",
        access=MIRRORED_ACCESS,
        credential_mode="connected",
        owner_subject="ada@example.com",
    )
    shared, one = source_store.shared_sources_of, client.query_one

    async def registry(org: str, kinds: Any, **kw: Any) -> list[KnowledgeSource]:
        await shared(org, kinds, **kw)
        return centrals

    async def grant(sql: str, *args: Any, **kw: Any) -> Any:
        row = await one(sql, *args, **kw)
        return {"role": "viewer"} if "namespace_grants" in sql else row

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(source_store, "shared_sources_of", registry)
        patch.setattr(client, "query_one", grant)
        cover = await source_covering.cover_for(person, {"tenant_key": tenant})
        assert cover is not None
        await cover.prefetch([mirror_uri("linear://org-1/issue/i1", "s-ada")])
    assert len(client.sent) >= 4


# Each decision funnel, driven against the recording client.
async def _duplicate_preview(client: _SettingsRecorder) -> None:
    from server.memory.api.models_graph import MemoryDedupListInput
    from server.memory.app.dedup import handle_memory_dedup_list

    read = client.query_all

    async def rows(sql: str, params: Any = None, **kwargs: Any) -> list[dict[str, Any]]:
        assert ch.sequential_reads_active()
        await read(sql, params, **kwargs)
        if "AS dup_count" in sql:
            return [{"canonical_id": "00000000-0000-0000-0000-000000000001", "dup_count": 1}]
        if "AS head_status" in sql:
            return [
                {
                    "namespace": "ns",
                    "id": "00000000-0000-0000-0000-000000000001",
                    "deleted_at": None,
                    "head_status": "active",
                    "redacted": False,
                }
            ]
        return []

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", rows)
        await handle_memory_dedup_list(MemoryDedupListInput(org="acme", namespace="ns"))
    assert len(client.sent) == 3  # groups, original labels and all live holders of the IDs
    assert not ch.sequential_reads_active()


async def _screen_term_reads(client: _SettingsRecorder) -> None:
    """The reads of an org's outbound screen terms, which decide what an answer for a
    shared audience may carry: the screen's probe and load
    (`outbound_screen.current_terms`) and a page of the list. Each reads at sequential
    consistency too, so a change through one replica applies to the next screen on
    another."""
    recorder: Any = client
    await screen_terms_store.probe("acme", ch=recorder)
    await screen_terms_store.load("acme", 10, ch=recorder)
    await screen_terms_store.page("acme", after="", limit=10, contains="x", ch=recorder)
    assert len(client.sent) == 3
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


# An agent's change of an assignment over MCP, which keeps the digest the source holds.
_ASSIGNMENT = KnowledgeSourceWorkerAssignInput(
    org="acme",
    namespace="docs",
    name="wiki",
    worker_subject="sa:docs-sync",
    reader="http_mapped",
    ref="pages-1",
    generation=1,
    profile_digest="ab" * 32,
    selection="selected",
    items=[{"id": "page-1"}],
)


async def _assignment_bound_under_lease(client: _SettingsRecorder) -> None:
    """The handler's read, under the sources lease, of the digest the source holds: the
    recording client holds no source, so the call is refused."""
    with pytest.MonkeyPatch.context() as patch, invocation.bind({"transport": "mcp"}):
        patch.setattr(assigned_sources, "caller_in", lambda _org: "ada")
        request = assigned_sources._request(_ASSIGNMENT)
        with pytest.raises(AuthInsufficientError):
            await assigned_sources._require_bound_over_mcp(request)


async def _label_sets_holding_own_rows(client: _SettingsRecorder) -> None:
    """Which of a shadow's label sets hold a row the reader wrote, for a read that serves its
    own per-item rows: it checks the items of those sets alone, and its run's read record
    notes no other."""
    facts = per_item_scope.RequestFacts(op="memory.search", transport="http", own_actor="human:x")
    own = per_item_scope.resolve(per_item_scope.CensusClass.READ, "own", facts)
    carried = [namespace_labels.ShadowSet(7, ("team#0",), 9, 1)]
    with per_item_scope.bound(own):
        await namespace_labels._holding_own_rows("acme", {"team~derived": carried})


async def _record_writers(client: _SettingsRecorder) -> None:
    """The writers of the active records memory.record.history judges by their memory
    rows, read for a request whose label scope leaves rows out."""

    async def narrowing(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={"team": ("ops#0:default_label",)})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(label_scope, "_loader", narrowing)
        await record_query.hidden_records(
            "acme",
            "team",
            ["00000000-0000-4000-8000-00000000000b"],
            ch=client,  # type: ignore[arg-type]
        )


async def _past_time_hidden_heads(client: _SettingsRecorder) -> None:
    """The heads a past-time list counts for the keys its naming statement leaves out for
    a hidden version that decides at the time asked (`past_time.heads_behind` with
    `listed`), read for a request whose label scope leaves rows out: the statement finds
    those keys in the rows the label condition refuses, so a granule the condition cache
    skipped before a label set was removed would hide a key the page counts."""

    async def narrowing(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={"team": ("ops#0:default_label",)})

    now = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(label_scope, "_loader", narrowing)
        await past_time_store.heads_behind(
            past_time_store.ScopeQuery("acme", "team", "*", "*", "*"),
            1,
            scope=WHOLE_NAMESPACE,
            after=None,
            up_to=None,
            since_s=0,
            margin_s=60,
            listed=past_time_store.Listed(
                None, None, now, list_served_statuses(), stated_dates_only=False
            ),
            ch=client,  # type: ignore[arg-type]
        )
    assert len(client.sent) == 1


async def _record_history_start(client: _SettingsRecorder) -> None:
    """Where the record history starts, for a past-time record query whose label scope
    leaves out a removal: it leaves out the records whose writer's memory row carries one,
    judged as `hidden_records` judges them."""
    label = LabelScope(targets=("team",), unheld={"team": ("ops#0:default_label",)})
    await record_query.record_history_start("acme", "team", label, ch=client)  # type: ignore[arg-type]


async def _record_conflicts(client: _SettingsRecorder) -> None:
    """The record conflicts for a request whose label scope leaves out a removal: a row is
    served only when its records are, those whose writer's memory row carries one left
    out as `hidden_records` judges them."""
    label = LabelScope(targets=("team",), unheld={"team": ("ops#0:default_label",)})
    conflicts = MemoryRecordConflictsInput(org="acme", namespace="team")
    await record_query.record_conflicts(conflicts, label, ch=client)  # type: ignore[arg-type]


async def _record_conflicts_quoted_writers(client: _SettingsRecorder) -> None:
    """Under the Postgres authority, the writers of the records a page of record
    conflicts quotes: each is judged by its memory head there, so the read of the writers
    decides which of the page's rows are served."""
    quoting = {"schema_name": "vendor", "memory_key": "k1", "prid": _A_RECORD, "irid": _A_RECORD}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pg, "enabled", lambda: True)
        await record_query.quoting_served("acme", "team", [quoting], client)  # type: ignore[arg-type]
    assert client.sent[-1][0].startswith("SELECT DISTINCT toString(record_id) AS rid")


async def _record_query(client: _SettingsRecorder) -> None:
    """memory.record.query for a request whose label scope leaves out a removal, now and
    at a past time: its statement leaves out the records whose writer's memory row carries
    one, as `hidden_records` judges them, before its LIMIT, and a past-time read that
    serves nothing asks where the record history starts, judged the same way."""
    from server.core.past_time import Instants
    from server.memory.app import past_time, past_time_records

    async def narrowing(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={"team": ("ops#0:default_label",)})

    async def no_erasure(*_: Any) -> past_time.Fence:
        return past_time.Fence()

    query = MemoryRecordQueryInput(org="acme", namespace="team", schema_name="vendor")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(label_scope, "_loader", narrowing)
        patch.setattr(records, "get_client", lambda: client)
        patch.setattr(past_time_records, "get_client", lambda: client)
        patch.setattr(past_time, "_fence", no_erasure)
        await records._matching(query, await label_scope.scope("acme", ["team"]))
        await past_time_records.query_at(query, Instants("record", 1_700_000_000_000_000_000))


async def _record_reads_under_a_plain_scope(client: _SettingsRecorder) -> None:
    """memory.record.query now and at a past time, the start of the record history and
    memory.record.conflicts, for a request whose label scope leaves out no row: each
    statement leaves out the record of a memory whose row is `high` in any version, so it
    decides what the read serves under any scope."""
    from server.core.past_time import Instants
    from server.memory.app import past_time, past_time_records

    async def no_erasure(*_: Any) -> past_time.Fence:
        return past_time.Fence()

    label = LabelScope(targets=("team",))
    query = MemoryRecordQueryInput(org="acme", namespace="team", schema_name="vendor")
    conflicts = MemoryRecordConflictsInput(org="acme", namespace="team")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(records, "get_client", lambda: client)
        patch.setattr(past_time_records, "get_client", lambda: client)
        patch.setattr(past_time, "_fence", no_erasure)
        await records._matching(query, label)
        await past_time_records.query_at(query, Instants("record", 1_700_000_000_000_000_000))
    await record_query.record_history_start("acme", "team", label, ch=client)  # type: ignore[arg-type]
    await record_query.record_conflicts(conflicts, label, ch=client)  # type: ignore[arg-type]


_A_RECORD = "00000000-0000-4000-8000-00000000000b"


async def _record_history_versions(client: _SettingsRecorder) -> None:
    """The versions memory.record.history reads of a record, under a label scope that
    leaves out no row, and those a read for an audience left out: each statement leaves
    out the record of a memory whose row is `high` in any version. The field states, read
    for the versions served, decide nothing and are not recorded."""

    class _Versions:
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
            if "loom.memory_record_versions" in sql:
                return await client.query_all(sql, params, **kw)
            return []

    label = LabelScope(targets=("team",))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(records, "get_client", _Versions)
        await records._record_rows("acme", "team", [_A_RECORD], history=True)
    await record_query.history_audience_cost("acme", "team", _A_RECORD, label, ch=client)  # type: ignore[arg-type]


async def _record_audience_cost(client: _SettingsRecorder) -> None:
    """The records a memory.record.query for an audience left out: the statement leaves
    out the record of a memory whose row is `high` in any version, as the page does."""
    query = MemoryRecordQueryInput(org="acme", namespace="team", schema_name="vendor")
    await record_query.audience_cost(query, LabelScope(targets=("team",)), ch=client)  # type: ignore[arg-type]


async def _search_records_leg(client: _SettingsRecorder) -> None:
    """The records leg of memory.search, for one agent's private rows: its statement
    leaves out, before its LIMIT, a record whose writer's memory row the search's label
    scope leaves out or is `high` in any version."""
    from server.memory.app.retrieval.side_legs import _search_memory_records
    from server.memory.domain.search_types import SearchQuery

    query = SearchQuery(
        org="acme",
        namespace="team",
        scope="private",
        agent="a",
        embedding_model="m",
        query_vec=[],
        top_k=5,
        query_text="vendor rating",
        label=LabelScope(targets=("team",)),
    )
    await _search_memory_records(client, query)  # type: ignore[arg-type]


async def _accountable_reread(client: _SettingsRecorder) -> None:
    """A user erasure's read again, under a namespace's sources lease, of the rows whose
    bindings name the person: the live rows it writes `<erased>` on. It reads at
    sequential consistency too, so a row another replica just wrote is not missed."""
    named = Binding("group:eng", "C0ENG", False, "ada")
    held = KnowledgeSource(
        "acme", "docs", "notes", "mcp", "s1", audience_admission=(Enrolment("bot", (named,)),)
    )

    @asynccontextmanager
    async def lease(org: str, namespace: str) -> AsyncIterator[None]:
        yield

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pg, "enabled", lambda: False)
        patch.setattr(source_ops, "sources_lease", lease)
        patch.setattr(source_ops.store, "admission_holders", AsyncMock(return_value=[held]))
        assert await source_ops.forget_accountable("acme", {"ada"}) == (0, [])
    assert len(client.sent) == 1
    assert client.sent[0][1].get("select_sequential_consistency") == 1


async def _audience_read_lists(client: _SettingsRecorder) -> None:
    """The list check of a bot's read under a group audience, which decides the copies it
    serves: the group rows its people's lists name (`item_check.lists_admitting`) and, on
    an observed source, the presenter sets that hold them (`presenters.sets_holding`),
    which a binding's dry run reads as no decision."""
    ada = "ada@example.com"
    bound = audience_admission.Bound(
        people=(ada,), spellings={ada: (ada,)}, presenting=frozenset({ada})
    )
    known = {ada: ReaderIdentity(ada, frozenset({ada}), frozenset())}
    for observed, access in (
        (False, AccessList(groups=("eng",))),
        (True, AccessList(presenters="f" * 32)),
    ):
        await audience_admission.people_admitted(
            "acme",
            ("acl-mirror", "src-1"),
            [access],
            bound,
            observed=observed,
            evidence=GroupEvidence(),
            bound_s=60,
            identities=known,
        )


async def _rolling_pass_states(client: _SettingsRecorder) -> None:
    """The rolling leg's read, once a pass, of its sources' sync states, which decide each
    one's window and whether it is swept (`rolling_sweep.run_once`). The fleet gate and the
    removed sources are stood in, and the pass starts past its deadline, so it sweeps
    nothing. The one statement is checked to be the sync-state read by its text: the count
    alone holds only because the unit suite stands in for the card read
    (`catalog.read_cards`, `tests/unit/conftest.py`), and would pass for a pass that sent
    the card read in its place."""
    reads: Any = SimpleNamespace(active_sources=AsyncMock(return_value=[_ASSIGNED]))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(rolling_sweep, "get_client", lambda: client)
        patch.setattr(machines, "fleet_at", AsyncMock(return_value=True))
        patch.setattr(source_store, "removed_sources", AsyncMock(return_value=[]))
        await rolling_sweep.run_once(stop_at=0.0, reads=reads)
    states = f"SELECT state_key, state_value, detail FROM {source_store.STATE_TABLE} FINAL"
    assert [sql.startswith(states) for sql, _ in client.sent] == [True], client.sent


async def _rolling_homes(client: _SettingsRecorder) -> None:
    """The rolling pass's read of the live mirror a mirrored source's copies live in
    (`rolling_sweep._homed`): a mirror it misses leaves the source with no home, neither
    swept nor counted overdue."""
    src = KnowledgeSource("acme", "docs", "drive", "gdrive", "s3", access=MIRRORED_ACCESS)
    assert await rolling_sweep._homed([src]) == [src]
    assert len(client.sent) == 1 and "FROM loom.knowledge_mirrors FINAL" in client.sent[0][0]


async def _rolling_heartbeats(client: _SettingsRecorder) -> None:
    """The rolling leg's read of the older builds' heartbeats
    (`rolling_sweep._Heartbeats.older_until`), which decides whether a source's decisions
    are stamped by revision or once a window, and which reads of its edges count. The
    recorder's row names a live older process."""
    now = datetime(2026, 6, 1, tzinfo=UTC)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(rolling_sweep, "get_client", lambda: client)
        bounds = await rolling_sweep._Heartbeats().older_until(now)
    assert bounds is not None and bounds[0] > now
    assert len(client.sent) == 1 and "AS newest_age_ms" in client.sent[0][0]


async def _rolling_stamp(client: _SettingsRecorder) -> None:
    """The rolling leg's stamp of the decisions citing a source's copies
    (`decision_lineage.mark_source`): its read of the source's edges a page at a time, its
    read of those of the addresses a hold left, and its write's read back, which decide
    what is stamped and whether the stamping is complete. The first page answers one live
    edge, which the recorder's read back finds unwritten."""
    edge = dataclasses.replace(_EDGE, source_name="notes", version=1)
    real = decision_sources.edges_of_source

    async def page(*args: Any, **kwargs: Any) -> list[LineageEdge]:
        await real(*args, **kwargs)
        return [edge]

    async def none_held(_uris: Sequence[str]) -> tuple[str, ...]:
        return ()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(decision_sources, "edges_of_source", page)
        for uris in (None, [edge.source_uri]):
            marked = await decision_lineage.mark_source(
                "acme",
                "docs",
                "notes",
                cause=rolling_sweep.CAUSE,
                pass_id="p1",
                held=none_held,
                uris=uris,
            )
            assert marked.marked == 0
    # The page, the rewrite, its read back, and the addresses' edges.
    assert len(client.sent) == 4


# A rolling sweep's budget with time left, and an address of its source.
_OPEN_BUDGET: Any = SimpleNamespace(exhausted=lambda: False)
_ROLLED = "https://example.com/a"


async def _rolling_retired_heads(client: _SettingsRecorder) -> None:
    """The rolling sweep's read of the heads of the addresses its stale chunks hold with no
    live copy (`rolling_sweep._retired_heads`): a deleted head it misses keeps that retired
    copy past the window. The recorder answers no head, so no removal is read."""
    found = await rolling_sweep._retired_heads(
        "acme", "docs", [_ROLLED], _OPEN_BUDGET, rolling_sweep.Tally()
    )
    assert found == [] and len(client.sent) == 1


async def _rolling_retired_removals(client: _SettingsRecorder) -> None:
    """The rolling sweep's read of the removals of the addresses whose head is deleted
    (`rolling_sweep._retired_heads`), which leaves those a privacy removal took to its own
    purge. The head read is stood in with a deleted head."""
    gone = document_state.HeadFacts(1, True, None, "-", "d1", 1, {}, ())
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(document_state, "head_facts", AsyncMock(return_value={_ROLLED: gone}))
        found = await rolling_sweep._retired_heads(
            "acme", "docs", [_ROLLED], _OPEN_BUDGET, rolling_sweep.Tally()
        )
    assert found == [_ROLLED] and len(client.sent) == 1


async def _rolling_version_heads(client: _SettingsRecorder) -> None:
    """The rolling sweep's read of the heads of the live copies whose versions below are
    past the window (`rolling_sweep._purge_versions`): the head's revision is the floor
    the purge removes below. The recorder answers no head, so nothing is purged."""
    await rolling_sweep._purge_versions(
        _ASSIGNED, "docs", "tag", [_ROLLED], EMPTY, _OPEN_BUDGET, rolling_sweep.Tally()
    )
    assert len(client.sent) == 1


async def _stored_apart_link_repair(client: _SettingsRecorder) -> None:
    """The repair's read of whether the rows a capture stored apart still stand for the
    versions it stored, before it links them, and its read of the links to retire of a
    row it finds gone."""
    failure = projection_failures.ProjectionFailureRow(
        failure_id="f1",
        org="acme",
        namespace="team~derived",
        agent="a",
        projection=projection_failures.BELIEF_SOURCES_APART,
        source_operation="memory.set_from_messages",
        source_resource_id="r",
        memory_keys=["k"],
        error_type="RuntimeError",
        error_message="insert failed",
        payload={
            "evidence_ids": ["00000000-0000-4000-8000-00000000000b"],
            "memory_ids": ["00000000-0000-4000-8000-00000000000a"],
            "versions": {"00000000-0000-4000-8000-00000000000a": {"version": 7}},
        },
    )
    reason = await projection_failures._retry_apart_links(
        failure, ["00000000-0000-4000-8000-00000000000b"], ch=client
    )
    assert reason == "version_changed"


async def _stored_apart_link_repair_under_postgres(client: _SettingsRecorder) -> None:
    """Under the Postgres authority, the repair's read of whether ClickHouse holds each
    standing row at its head's version before it links it: the recorder answers none, so
    the repair raises and links nothing."""
    mid = "00000000-0000-4000-8000-00000000000a"
    failure = projection_failures.ProjectionFailureRow(
        failure_id="f1",
        org="acme",
        namespace="team~derived",
        agent="a",
        projection=projection_failures.BELIEF_SOURCES_APART,
        source_operation="memory.set_from_messages",
        source_resource_id="r",
        memory_keys=["k"],
        error_type="RuntimeError",
        error_message="insert failed",
        payload={
            "evidence_ids": ["00000000-0000-4000-8000-00000000000b"],
            "memory_ids": [mid],
            "versions": {mid: {"version": 7, "label_set_id": 0, "reach_removed": []}},
        },
    )
    head = _HEAD.model_copy(
        update={"namespace": "team~derived", "memory_id": mid, "version": 7, "label_set_id": 0}
    )

    async def authority(*_: Any, **__: Any) -> dict[str, Any]:
        return {mid: head}

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("server.core.pg.enabled", lambda: True)
        patch.setattr("server.memory.store.heads_by_ids_for_write", authority)
        with pytest.raises(ValueError, match="not in ClickHouse"):
            await projection_failures._retry_apart_links(
                failure, ["00000000-0000-4000-8000-00000000000b"], ch=client
            )
    assert [sql[:60] for sql, _ in client.sent] == [
        "SELECT org, namespace, agent, user_id, session_id, memory_ke"
    ]


async def _restored_link_retirement(client: _SettingsRecorder) -> None:
    """A restore's read, before its first batch, of every head of its ids in the shadow."""
    row = {
        "org": "acme",
        "namespace": "team~derived",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "k",
        "memory_id": "00000000-0000-4000-8000-00000000000a",
        "input_namespaces": ["hr#0"],
        "reach_removed": [],
    }
    await snapshot_rows.ShadowHeads.read([row], ch=client)


async def _stored_apart_target_recheck(client: _SettingsRecorder) -> None:
    """The recheck's read of a found head's key in the target, a newer version there
    leaving the shadow's standing for nothing."""
    head = _HEAD.model_copy(update={"namespace": "team~derived"})

    async def found(*a: Any, **kw: Any) -> dict[str, Any]:
        return {_HEAD.memory_id: [head]}

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(memory_evidence, "heads_of_ids_for_write", found)
        await memory_evidence.unlink_moved(
            "acme",
            "team~derived",
            {_HEAD.memory_id: ("deploy_day", 1, None)},
            ["00000000-0000-4000-8000-00000000000b"],
            ch=client,
        )


async def _rollback_heads(client: _SettingsRecorder) -> None:
    """A rollback's read of the heads its reinstated versions are put back over."""

    async def versions(*a: Any, **kw: Any) -> list[MemoryRow]:
        return [_HEAD]

    action = RollbackAction(
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="deploy_day",
        action="reinstate",
        version_from=2,
        version_to=1,
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("server.memory.store.fetch_version_rows", versions)
        await namespace_rollback._reinstated("acme", "team", [action], ch=client)


async def _rollback_plan(client: _SettingsRecorder) -> None:
    """A rollback's read of each key's version as of the instant, which decides what is
    put back as the key's head."""
    await namespace_rollback.change_rows(
        "acme",
        "team",
        5,
        memory_keys=None,
        limit=10,
        retention_days=None,
        now=naive_utc_now(),
        ch=client,
    )


async def _rollback_label_notes(client: _SettingsRecorder) -> None:
    """A rollback's read of the labels of the versions that come into its caller's reads
    past the bound, which the request's audit rows are kept under."""
    await namespace_rollback.note_seen(
        "acme",
        "team~derived",
        RollbackPlan(seen_reinstate=1),
        memory_keys=["deploy_day"],
        version_at=5,
        retention_days=None,
        now=naive_utc_now(),
        ch=client,
    )


async def _rollback_seen_notes(client: _SettingsRecorder) -> None:
    """A rollback's read of the versions that come into its caller's reads within the
    bound, whose labels the request's audit rows are kept under."""
    seen = RollbackAction("a", "-", "-", "deploy_day", "reinstate", 0, 1)
    await namespace_rollback.note_seen(
        "acme",
        "team~derived",
        RollbackPlan(seen=[seen], seen_reinstate=1),
        memory_keys=["deploy_day"],
        version_at=5,
        retention_days=None,
        now=naive_utc_now(),
        ch=client,
    )


async def _viewer_compute(client: _SettingsRecorder) -> None:
    """A compute read by a caller who is not an org admin: the compute statement, which
    leaves the held and marked rows out, so its answer decides which calls the caller reads
    the compute of. The query log's first day, which decides none, is stood in for."""
    from server.insights.api.models_cost import CostSummaryInput
    from server.insights.app import cost as cost_app
    from server.insights.store import cost as cost_store
    from server.insights.store import usage_measures

    async def no_log_read(*_a: Any, **_k: Any) -> None:
        return None

    day = date(2026, 3, 30)
    inp = CostSummaryInput(
        org="acme", namespace="team-a", from_date=day, to_date=day, measures=["compute"]
    )
    scope_where, scope_params = cost_store.namespace_scope("team-a")
    where, params = cost_store.summary_where(
        "acme", day, day, scope_where=scope_where, scope_params=scope_params, filters={}
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cost_app, "_org_admin", lambda org: False)
        patch.setattr(usage_measures, "compute_from", no_log_read)
        await cost_app._compute(
            inp,
            [{}],
            dims=[],
            where=where,
            params=params,
            groups=None,
            ch=client,  # type: ignore[arg-type]
        )
    # The recorder keeps each statement's first 120 characters.
    ((sql, _),) = client.sent
    assert "compute_cpu_s" in sql


async def _viewer_item_work_probes(client: _SettingsRecorder) -> None:
    """An org-wide summary by a caller who does not read a mirror's spend, whose scope lists
    no namespace: the read of the namespaces its rows of work on a source's items are in,
    whose answer decides which registry it reads, the read of the sources its
    re-derivation rows book to, which decides which of those it keeps, and the registry
    statement. The recorder answers none, so that statement names no namespace; it is sent
    all the same, so an unread registry fails the summary."""
    from server.auth.context import OrgScopeFilter
    from server.insights.api.models_cost import CostSummaryInput
    from server.insights.app import cost as cost_app
    from server.insights.store import cost as cost_store
    from server.knowledge.store import sources as sources_store

    day = date(2026, 3, 30)
    inp = CostSummaryInput(org="acme", from_date=day, to_date=day)
    scope = OrgScopeFilter(accessible=True, where="", params={}, names=None)
    where, params = cost_store.summary_where(
        "acme", day, day, scope_where="", scope_params={}, filters={}
    )
    await cost_app._source_cut(inp, where, params, client, include_marked=False, scope=scope)  # type: ignore[arg-type]
    (worked, _), (rederived, _), (registry, _) = client.sent
    assert "DISTINCT namespace" in worked and "AS source" in rederived
    assert registry.startswith(f"SELECT {sources_store._JUDGED_COLUMNS} FROM")


async def _viewer_registry_reads(client: _SettingsRecorder) -> None:
    """A summary of one namespace by a caller who does not read a mirror's spend: the read
    of the sources its re-derivation rows book to, and the registry reads, of its
    namespace and of those sources, whose answers decide which of its rows of work on a
    source's items the caller reads."""
    from server.insights.api.models_cost import CostSummaryInput
    from server.insights.app import cost as cost_app
    from server.insights.store import cost as cost_store
    from server.knowledge.store import sources as sources_store

    recorded = client.query_all

    async def query_all(sql: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        rows = await recorded(sql, *args, **kwargs)
        return [{"source": "00000000-0000-4000-8000-0000000000c1"}] if "AS source" in sql else rows

    client.query_all = query_all  # type: ignore[method-assign]
    day = date(2026, 3, 30)
    inp = CostSummaryInput(org="acme", namespace="team", from_date=day, to_date=day)
    where, params = cost_store.summary_where(
        "acme",
        day,
        day,
        scope_where=" AND namespace = {ns:String}",
        scope_params={"ns": "team"},
        filters={},
    )
    await cost_app._source_cut(inp, where, params, client, include_marked=False, scope=None)  # type: ignore[arg-type]
    sent = [sql for sql, _ in client.sent]
    assert len(sent) == 3 and "AS source" in sent[0]
    # The recorder keeps a statement's head: each registry read names only judged columns.
    assert all(sql.startswith(f"SELECT {sources_store._JUDGED_COLUMNS} FROM") for sql in sent[1:])


# A text longer than `refusals.ANCHOR` tokens, which carries an anchor: the hash of its
# first run of that many tokens.
_LONG_TEXT = "one two three four five six seven eight nine ten"
_LONG_ANCHOR = refusal_domain.literal(refusal_domain.tokens(_LONG_TEXT))[-1][2]
_REFUSAL_KEY = ("acme", "team", "ada")


def _refusal_answers(
    client: _SettingsRecorder, read: list[str], *, match: bool = False
) -> Callable[..., Awaitable[Rows]]:
    """`client.query_all` answering each statement of a ClickHouse refusal probe so that
    the next one is sent: the policy read and the read of a scope's sizes find an anchor,
    and each anchor read finds `_LONG_TEXT`'s own, so its passage is looked up too. With
    `match` the write fence's digest lookup finds a row, so a group's probe matches."""
    anchor = {"units": 10, "size": 10, "anchor": _LONG_ANCHOR, "held_kind": "namespace"}
    answers: dict[str, Rows] = {
        "AS erasure_value": [{"units": 0, "erasure_type": "", "erasure_value": ""}],
        "AS anchor": [{**anchor, "holder": ""}],
        "AS held FROM": [{"units": 10, "held_kind": "namespace", "holder": "", "held": "anchor"}],
    }
    if match:
        answers["SELECT 1 FROM loom.memory_refusals"] = [{"1": 1}]
    return _answering(client, answers, read)


def _refusal_probe(
    probe: Callable[[_SettingsRecorder], Awaitable[Any]],
    statements: int,
    *,
    match: bool = False,
    legs: Sequence[str] = (),
) -> Callable[[_SettingsRecorder], Awaitable[None]]:
    """`probe` answered by `_refusal_answers`: it sends `statements` statements, each at
    sequential consistency, the first of which holds each of `legs`."""

    async def probed(client: _SettingsRecorder) -> None:
        read: list[str] = []
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(client, "query_all", _refusal_answers(client, read, match=match))
            await probe(client)
        assert len(read) == statements, read
        assert all(leg in read[0] for leg in legs), read[0]
        assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)

    return probed


# The policy read's legs of the unfinished erasures and of those requested since the
# captures a write lands were accepted (`refusals._CH_OPEN_ERASURES`, `_CH_ERASED_SINCE`).
_OPEN_ERASURES_LEG = "WHERE status IN ('queued', 'in_progress', 'failed')"
_ERASED_SINCE_LEG = "WHERE requested_at > {accepted:DateTime64(3)}"


def _intake(client: _SettingsRecorder) -> Awaitable[None]:
    return refusals.check_intake(
        client,  # type: ignore[arg-type]
        {"org": "acme", "namespace": "team", "user_id": "ada"},
        _LONG_TEXT,
    )


async def _landing_intake(client: _SettingsRecorder) -> None:
    """The intake's check of captures that land after their answer, which refuses them
    for good when an erasure requested since their acceptance reaches them."""
    with refusals.landing_captures(datetime(2026, 1, 1)):
        await _intake(client)


async def _blacklist_cache_reads(client: _SettingsRecorder) -> None:
    """The reads a replica's blacklist cache is loaded by: the watermark, every org's
    patterns and the patterns of the orgs a refresh reads again."""
    await blacklist_store.version_watermark(ch=client)  # type: ignore[arg-type]
    await blacklist_store.active_patterns(ch=client)  # type: ignore[arg-type]
    await blacklist_store.active_patterns(orgs=["*", "acme"], ch=client)  # type: ignore[arg-type]
    assert len(client.sent) == 3


async def _vector_retirement(client: _SettingsRecorder) -> None:
    """A vector retirement's erasure-only probe of a tombstone whose head is gone (the
    policy read and the digest lookup of its excerpt), at sequential consistency. The
    delete of the vector's older rows that follows is no read, and is sent outside the
    decision block: the recorder keeps it apart."""
    row = {
        "org": "acme",
        "namespace": "team",
        "agent": "bot",
        "user_id": "ada",
        "session_id": "-",
        "scope": "user",
        "embedding_model": "m1",
        "memory_key": "k",
        "version": 2,
        "tombstoned_at": datetime(2026, 1, 1),
        "content_sha256": "",
        "content_excerpt": "a value",
    }
    deletes: list[dict[str, Any]] = []

    async def execute(sql: str, params: Any = None, settings: Any = None, **_: Any) -> int:
        deletes.append(ch.statement_settings(sql, settings))
        return 0

    retired: list[dict[str, Any]] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "execute", execute)
        patch.setattr(refusals.index_state, "request_purge", AsyncMock())
        await refusals._embedding_retirements(
            client,  # type: ignore[arg-type]
            [row],
            [],
            lambda _uncertain: None,
            retired,
        )
    assert retired == [row] and len(client.sent) == 2, client.sent
    assert [sent.get("use_query_condition_cache") for sent in deletes] == [None]
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


async def _erasure_refusal_capture(client: _SettingsRecorder) -> None:
    """A user erasure's capture of the refusals the user's rows hold, with ClickHouse
    alone: the summaries other users hold of the user's memory rows and search
    documents, then a page of each source, at sequential consistency. The page of the
    user's memory rows holds one, whose refusals are inserted: a write, sent without the
    setting. The fence its drain takes is the unit suite's lease store, not the
    recorder."""
    columns = ("namespace", "agent", "user_id", "session_id", "memory_key", "version")
    key = ("team", "bot", "ada", "-", "k", 1)
    row = {"org": "acme", **dict(zip(columns, key, strict=True)), "value_json": "{}"}
    page = [{**row, "value": '"a value"', "page_key": key}]
    inserts: list[tuple[str, Any]] = []

    async def insert(table: str, rows: Any, settings: Any = None, **_: Any) -> None:
        inserts.append((table, ch.query_settings(settings).get("use_query_condition_cache")))

    read: list[str] = []
    answers = {"AS page_key FROM loom.memory_versions": page}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        patch.setattr(client, "insert", insert)
        await refusal_steps.capture_user("acme", "ada")
    assert len(read) == len(refusal_steps._sources()) + 2, read
    assert inserts == [("loom.memory_refusals", None)]
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


async def _native_dependents_capture(client: _SettingsRecorder) -> None:
    """Under the Postgres authority, the capture of the chunks and search documents of
    the rows a native delete removes: a page of each, at sequential consistency. No page
    holds a row, so nothing is recorded on the delete's transaction."""
    conn = SimpleNamespace(execute=AsyncMock())
    row = {"org": "acme", "namespace": "team", "agent": "bot", "user_id": "ada"}
    await refusal_steps.capture_native_chunks(conn, [{**row, "memory_key": "k"}], "ada")
    assert len(client.sent) == 2, client.sent
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


# A fact stored apart in a derived shadow, and the label set a reader of it reads there.
_APART_SHADOW, _APART_SET = "team~derived", 7


def _apart_hit() -> _MemorySearchHit:
    """A search hit of the fact stored in `_APART_SHADOW` under key `k`."""
    hit = _MemorySearchHit(
        memory_key="k",
        memory_type="semantic",
        content_excerpt="x",
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
    )
    hit._row_identity = ("a", "u", "-")
    hit._row_namespace = _APART_SHADOW
    return hit


@contextmanager
def _reads_apart_shadow() -> Iterator[None]:
    """A request whose labels read `_APART_SET` in the shadow, so a hit stored there is
    read under it."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={_APART_SHADOW: (_APART_SET,)})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(label_scope, "_loader", loader)
        yield


async def _evidence_links(client: _SettingsRecorder) -> None:
    """memory.evidence's read of the links of the row its head read resolved, with the
    newest version that judges them in the same statement."""
    asked = MemoryEvidenceInput(org="acme", namespace="team", agent="a", memory_key="k")
    row = RowKey(_APART_SHADOW, "a", "u", "-", "k")
    with _reads_apart_shadow():
        links = await evidence_reads._belief_links(
            client, asked, "00000000-0000-4000-8000-00000000000a", row, WHOLE_NAMESPACE
        )
    assert links == []


async def _deep_pass_links(client: _SettingsRecorder) -> None:
    """memory.ask's deep pass's read of the links of a memory a hit names, with the head
    that judges them in the same statement."""
    with _reads_apart_shadow():
        turns = await deep_evidence.fetch_raw_evidence(
            search_input=MemorySearchInput(org="acme", namespace="team", query="q"),
            hits=[_apart_hit()],
            max_chars_per_memory=1000,
            max_chars_total=5000,
            held_out=False,
            ch=client,
        )
    assert turns == []


async def _source_passage_links(client: _SettingsRecorder) -> None:
    """Search's read of the links of a memory a hit names, for its source passage, with
    the head that judges them in the same statement."""
    asked = MemorySearchInput(org="acme", namespace="team", query="q", bodies="source")
    with _reads_apart_shadow(), pytest.MonkeyPatch.context() as patch:
        patch.setattr(search_payload, "get_client", lambda: client)
        assert await search_payload._source_passages([_apart_hit()], asked) == {}


async def _evidence_support_links(client: _SettingsRecorder) -> None:
    """Search's count of the links of the memories its hits name, which it weighs in its
    confidence, with the head that judges them in the same statement."""
    asked = MemorySearchInput(org="acme", namespace="team", query="q")
    with _reads_apart_shadow(), pytest.MonkeyPatch.context() as patch:
        patch.setattr(evidence_support, "get_client", lambda: client)
        assert await evidence_support._evidence_support_count(asked, [_apart_hit()]) == 0


async def _backlinks_evidence_links(client: _SettingsRecorder) -> None:
    """memory.backlinks' count of the turns the links of a key's memories name, with the
    heads that judge them in the same statement."""
    with _reads_apart_shadow():
        assert await evidence_support.key_support_count("acme", "team", "k", ch=client) == 0  # type: ignore[arg-type]


async def _operand_sweep_reads(client: _SettingsRecorder) -> None:
    """The reads the redacted operand sweep decides its walk and its delete by: the next
    namespace that holds an operand, where none ends the walk, and a page of the walk: its
    read of a namespace's keys, where a short one ends the namespace, the head read of
    each key, which says whether the key's head still holds a redacted text, and the
    count its delete runs on."""
    from server.memory.store import reads, redaction
    from server.memory.workers import redacted_operands

    recorder: Any = client
    await redaction.next_operand_namespace(("", ""), ch=recorder)
    # A key with a version stored with no content hash: its operands stored with none.
    key = {"agent": "a", "user_id": "-", "session_id": "-", "memory_key": "k", "stamped": ["0"]}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(redaction, "_default_client", lambda: recorder)
        patch.setattr(reads, "_default_client", lambda: recorder)
        async with _reads_answer(client, [key]):
            found, deleted = await redacted_operands._swept("acme", "ns", ("", "", "", ""))
    assert ([held.memory_key for held in found], deleted) == (["k"], 0)
    assert len(client.sent) == 4  # the namespace, the page's keys, the key's head, the count
    assert not ch.sequential_reads_active()


FUNNELS: dict[str, Callable[[_SettingsRecorder], Awaitable[Any]]] = {
    "namespace review gates": lambda c: review_gate.rule_of(c, "acme", "team"),  # type: ignore[arg-type]
    # Which live `high` heads have a live embedding row or a live chunk, whose rows the
    # sweep retires.
    "high rows with an embedding row": lambda c: sensitivity_sweep.retire_under_high(
        org="acme",
        namespace="team",
        page_size=10,
        max_keys=None,
        ch=c,  # type: ignore[arg-type]
    ),
    # Which writers of a long value's chunks hold a live `high` head: `memory.get` and the
    # `memory.ask` chunk lookups leave their chunks out.
    "long value chunks under a high head": lambda c: without_chunks_under_high(
        [
            {
                "memory_key": "chunk:memory.set:k:0",
                "namespace": "team",
                "parent_memory_key": "k",
                "agent": "a",
                "user_id": "-",
            }
        ],
        org="acme",
        namespace="team",
        ch=c,  # type: ignore[arg-type]
    ),
    # Whether a chunk writer's own writer holds a live `high` head of the key: it keeps
    # the chunks it inserted only when it holds none.
    "a chunk writer's high heads": lambda c: holds_high_head(
        "acme",
        ("team", "a", "-", "k"),
        ch=c,  # type: ignore[arg-type]
    ),
    "duplicate preview": _duplicate_preview,
    "redacted operand sweep reads": _operand_sweep_reads,
    "decision purge reads": _decision_purge_reads,
    "decision move reads": _decision_move_reads,
    "decision narrowing reads": _decision_narrowing_reads,
    "orphaned decisions": _orphaned_decisions,
    "decision sample rows": _decision_sample_rows,
    "decision sample admitted documents": _decision_sample_admitted_documents,
    "per-item review reads": _per_item_review_reads,
    "derived purge reads": _derived_purge_reads,
    # Which links of a memory a declassification retires before it widens the row.
    "declassified link retirement": lambda c: apart_turns.retire_links(
        "acme",
        "team~derived",
        "k",
        "00000000-0000-4000-8000-00000000000a",
        ch=c,  # type: ignore[arg-type]
    ),
    # Whether the rows a failed capture link stored apart stand at the versions it stored.
    "stored apart link repair": _stored_apart_link_repair,
    # Under the Postgres authority, whether ClickHouse holds those rows at their heads'
    # versions, which the links' readers judge them by.
    "stored apart link repair under postgres": _stored_apart_link_repair_under_postgres,
    # Whether a row stored apart still stands for the version a capture or repair linked.
    "stored apart link recheck": lambda c: memory_evidence.unlink_moved(
        "acme",
        "team~derived",
        {"00000000-0000-4000-8000-00000000000a": ("k", 7, None)},
        ["00000000-0000-4000-8000-00000000000b"],
        ch=c,
    ),
    # Which rows a restore puts back in a derived shadow under a label wider than the head
    # of their ids at their identity there, or than every head under their key, whose links
    # it retires.
    "restored rows' link retirement": _restored_link_retirement,
    # What a write that lands in a derived shadow where it has no head is judged by: every
    # head of its id under its key there.
    "heads of an id under its key": lambda c: labels.heads_under_keys(
        [
            {
                "org": "acme",
                "namespace": "team~derived",
                "memory_key": "k",
                "memory_id": "00000000-0000-4000-8000-00000000000a",
            }
        ],
        ch=c,
    ),
    # Whether the key of a row stored apart holds a newer version in the target.
    "stored apart link recheck in the target": _stored_apart_target_recheck,
    # What a rollback puts back over, and whose links it retires.
    "rollback heads": _rollback_heads,
    # Which version a rollback puts back: the one an `anonymize` expiry wrote, where one did.
    "rollback plan": _rollback_plan,
    # Which labels a rollback's audit rows are kept under, for the versions past its bound.
    "rollback label notes": _rollback_label_notes,
    # The same for the versions within its bound, read by identity.
    "rollback seen notes": _rollback_seen_notes,
    # What a copy rule's copy replaces, and whose links it retires.
    "copy heads": lambda c: copy_ops.copy_heads(
        [("acme", n, "-", "-", "-", "k") for n in ("team", "team~derived")], ch=c
    ),
    # Which of a memory's links its readers follow to turns, read at sequential consistency
    # after or with the head that judges them, so a replica that trails serves no link a
    # write retired before it stored a head admitting more readers.
    "memory.evidence links": _sequential(_evidence_links),
    "deep pass links": _sequential(_deep_pass_links),
    "source passage links": _sequential(_source_passage_links),
    # The counts that weigh those links, search's evidence support and memory.backlinks'
    # evidence count: a replica that trails a retirement would count a retired link.
    "evidence support links": _sequential(_evidence_support_links),
    "backlinks evidence links": _sequential(_backlinks_evidence_links),
    # Whether an exported namespace still owes a deletion a legal hold kept back, or holds
    # a copy a person erasure left unjudged.
    "instance export erasures": lambda c: instance_export._erasures(c, ["acme"]),
    "instance export owed deletions": lambda c: instance_export._refuse_owed_deletions(
        c, {"acme": ["team"]}
    ),
    # Whether an unfinished erasure holds back a document, a conversation turn, its vector
    # or a working-memory block before it is stored.
    "stored rows' erasure hold": lambda c: erasure_hold.hold(
        "acme",
        "team",
        what="A write",
        ch=c,  # type: ignore[arg-type]
    ),
    "working memory's erasure hold": lambda c: refusals.hold_stored(
        "acme",
        "team",
        what="A write",
        ch=c,  # type: ignore[arg-type]
    ),
    # The refusal policy's ClickHouse probes, each at sequential consistency: a write's
    # and the intake's check of its values against their writers' deletions and the
    # unfinished erasures, and of landing captures against the erasures requested since
    # their acceptance (the policy read with its erasure legs, the digest lookup, the
    # anchor read and the passage lookup), which a shared tombstone's and a vector
    # retirement's probes send too; a read's probe of the values it would serve, of one
    # group or of each value (the sizes read, the lookup in every probe's scopes, the
    # anchor read and the passage lookup), which a past-time read sends after its ledger
    # read; a batch's split, which probes a matched group's rows one at a time; and a
    # restore's whole-value lookup.
    "memory intake's refusal probe": _refusal_probe(_intake, 4, legs=[_OPEN_ERASURES_LEG]),
    "landing captures' refusal probe": _refusal_probe(
        _landing_intake, 4, legs=[_OPEN_ERASURES_LEG, _ERASED_SINCE_LEG]
    ),
    "read's refusal probe": _refusal_probe(
        lambda c: refusals.refused_values(
            c,  # type: ignore[arg-type]
            _REFUSAL_KEY,
            [_LONG_TEXT],
            erasure_only=False,
        ),
        4,
    ),
    "read's refusal probe of each value": _refusal_probe(
        lambda c: refusals.refused_each(
            c,  # type: ignore[arg-type]
            _REFUSAL_KEY,
            [_LONG_TEXT, "a value"],
            erasure_only=True,
        ),
        4,
    ),
    "batch's refused rows": _refusal_probe(
        lambda c: refusals.refused_rows(
            c,  # type: ignore[arg-type]
            [
                refusals.content_policy_row({"org": "acme", "namespace": "team"}, _LONG_TEXT),
                refusals.content_policy_row({"org": "acme", "namespace": "team"}, "a value"),
            ],
        ),
        6,
        match=True,
    ),
    "restore's whole-value refusal lookup": _refusal_probe(
        lambda c: refusals.refused_whole_texts(
            c,  # type: ignore[arg-type]
            "acme",
            "team",
            [("ada", _LONG_TEXT)],
        ),
        1,
    ),
    "vector retirement's refusal probe": _vector_retirement,
    # The reads an erasure records the refusals of its scope from, which refuse its
    # values from then on: the capture of a scope's rows, and under the Postgres authority
    # of the dependents of the rows a native delete removes. A user erasure's refusals
    # copied from ClickHouse into a restored Postgres, which then refuses by them.
    "erasure's refusal capture": _erasure_refusal_capture,
    "erasure's refusal capture of native dependents": _native_dependents_capture,
    "erasure's refusals copied after a restore": _sequential(
        lambda c: refusal_steps.copy_twin("acme", "user_id", "ada")
    ),
    # The blacklist's reads: those a replica's refusal cache is loaded by, the pattern a
    # remove or a sweep finds by id and authorizes by its scope, and the regexes of a
    # scope an add is capped by, read at sequential consistency.
    "blacklist cache reads": _blacklist_cache_reads,
    "blacklist pattern by id": lambda c: blacklist_store.find_active_pattern(
        "00000000-0000-4000-8000-00000000000b",
        org="acme",
        ch=c,  # type: ignore[arg-type]
    ),
    "blacklist regexes of a scope": _sequential(
        lambda c: _through(
            blacklist_guard, blacklist_guard.scope_program("namespace", "acme", "team"), c
        )
    ),
    # Whether the restored row of an erasure a reconcile holds back still runs.
    "erasure left to a reconcile": lambda c: ledger.leave_to_reconcile(
        [("acme", "00000000-0000-4000-8000-00000000000a")],
        ch=c,  # type: ignore[arg-type]
    ),
    # Whether the ledger holds a row of an erasure a reconcile holds back, which then
    # gets no waiting row from its entry.
    "erasure held back with a ledger row": lambda c: ledger.live_rows(
        [("acme", "00000000-0000-4000-8000-00000000000a")],
        ch=c,  # type: ignore[arg-type]
    ),
    # Which erasures left waiting for a reconcile a completing erasure of their scope
    # ends, whether the row of each still waits when it is written as completed, and
    # which of them read completed after that write.
    "erasures waiting for a reconcile": lambda c: ledger.waiting(
        "acme",
        "user_id",
        "ada",
        until=datetime(2026, 1, 1),
        ch=c,  # type: ignore[arg-type]
    ),
    "erasure wait ended": lambda c: ledger.end_waits(
        [("acme", "00000000-0000-4000-8000-00000000000a")],
        datetime(2026, 1, 1),
        ch=c,  # type: ignore[arg-type]
    ),
    # The erasure fences: which unfinished erasures hold back what a read serves (an
    # org's for the cached answers and originals, a namespace's for history and
    # past-time reads, whose memory read sends the fence with its refusal sizes), and
    # which erasures that will still run refuse a source add, are judged by a user
    # erasure's steps, or take a session delete. Each at sequential consistency.
    "erasure fence of an org": _sequential(
        lambda c: ledger.unfinished_since(
            "acme",
            1_767_200_000,
            60,
            ch=c,  # type: ignore[arg-type]
        )
    ),
    "erasure fence of a namespace": _sequential(
        lambda c: ledger.unfinished_reaching(
            "acme",
            "team",
            None,
            1_767_200_000,
            60,
            ch=c,  # type: ignore[arg-type]
        )
    ),
    "past-time memory read's erasure fence": _past_time_fence_and_sizes,
    # The other reads of the ledger an erasure's outcome rests on: the users a content
    # restore leaves out, whether the conflict resolver may write in an org and which
    # orgs its pass and a projection repair leave out, both at sequential consistency, and
    # the orgs whose just-written link rows of gone memories are dropped.
    "users a content restore leaves out": lambda c: content_restore_store.erasures_since(
        c,  # type: ignore[arg-type]
        "acme",
        datetime(2026, 1, 1),
    ),
    "orgs under erasure for the conflict resolver": _resolver_erasure_reads,
    "orgs whose new link rows of gone memories drop": lambda c: code_link_store.erasing_orgs(
        c,  # type: ignore[arg-type]
        ["acme"],
    ),
    "namespace erasures that will still run": _sequential(
        lambda c: ledger.open_namespace_erasures("acme", ch=c)  # type: ignore[arg-type]
    ),
    "user erasures that will still run": _sequential(
        lambda c: ledger.open_user_erasures("acme", ch=c)  # type: ignore[arg-type]
    ),
    "session sagas that will still run": _sequential(
        lambda c: ledger.open_session_sagas(
            "acme",
            "team",
            "s1",
            requester="ada",
            ch=c,  # type: ignore[arg-type]
        )
    ),
    "erasure residue census": lambda c: census.residue_census(
        "acme",
        "user_id",
        "ada",
        ch=c,  # type: ignore[arg-type]
        contact_keys=[],
        spellings=["ada"],
    ),
    # Whether a person already presents to an observed source, and how many others do: a
    # present is admitted, or refused at the cap, on these.
    "presenter rows": lambda c: presenter_store.own_rows("acme", ["src-1"], ["ada"], ch=c),  # type: ignore[arg-type]
    "presenter count": lambda c: presenter_store.joined_count(
        "acme",
        "src-1",
        besides="ada",
        ch=c,  # type: ignore[arg-type]
    ),
    # What an observed source's listing pass decides on: who presents and through which
    # listing, the addresses the listings it just completed hold, those a new listing
    # dropped, the presenter sets already interned, and the listings no row names any
    # more, which it deletes; and the tally a present, an update and inspect count.
    "presenter source rows": lambda c: presenter_store.source_rows("acme", "src-1", ch=c),  # type: ignore[arg-type]
    "presenter tally": lambda c: presenter_store.tally(
        "acme",
        "src-1",
        fresh_from=datetime(2026, 1, 1, tzinfo=UTC),
        now=datetime(2026, 1, 1, 1, tzinfo=UTC),
        ch=c,  # type: ignore[arg-type]
    ),
    "presenter superseded listings": lambda c: presenter_store.delete_superseded(
        "acme",
        "src-1",
        before=datetime(2026, 1, 1, tzinfo=UTC),
        ch=c,  # type: ignore[arg-type]
    ),
    "presenter current addresses": lambda c: presenter_store.current_addresses(
        "acme",
        "src-1",
        ch=c,  # type: ignore[arg-type]
    ),
    "presenter dropped addresses": lambda c: presenter_store.dropped_addresses(
        "acme",
        "src-1",
        "ada",
        before="p1",
        now="p2",
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "presenter known sets": lambda c: presenter_store.known_sets(
        "acme",
        "acl-mirror",
        ["f" * 32],
        ch=c,  # type: ignore[arg-type]
    ),
    # Which presenter sets of a page of observed copies name the reader: a copy is read,
    # and a person's own copy is left to it, on this.
    # The list check of a bot's read under a group audience.
    "audience read list check": _audience_read_lists,
    "presenter sets naming": lambda c: presenter_store.sets_naming(
        "acme",
        ["team.mirror"],
        ["set-1"],
        ["ada"],
        ch=c,  # type: ignore[arg-type]
    ),
    # The registry rows whose audience bindings may name an erased user as accountable,
    # those rows read again under their namespace's lease, and the older versions of the
    # registry's rows the step deletes when they name them.
    "audience admission holders": lambda c: source_store.admission_holders(
        "acme",
        frozen=True,
        ch=c,  # type: ignore[arg-type]
    ),
    "audience admission rows under the lease": _accountable_reread,
    "replaced audience admission versions": lambda c: (
        steps_knowledge_sources.delete_replaced_accountable(
            "acme",
            {"ada@example.com"},
            ch=c,  # type: ignore[arg-type]
        )
    ),
    # The presenter rows of a group's members on an observed source: a bot's read under the
    # group admits a copy only while each of them presents with a fresh listing.
    "presenter rows of people": lambda c: presenter_store.people_rows(
        "acme",
        "src-1",
        ["ada", "bo"],
        ch=c,  # type: ignore[arg-type]
    ),
    # Which presenters' current listing holds one address: an explanation says whether an
    # item is held back for the person alone on it.
    "presenter listing holders": lambda c: presenter_store.listing_holders(
        "acme",
        "src-1",
        "page/1",
        ch=c,  # type: ignore[arg-type]
    ),
    # A group audience's members as the source's evidence holds them: a bot's read under
    # the group admits a copy only while its list admits every one of them.
    "group member lists": lambda c: knowledge_access_store.group_member_lists(
        "acme",
        [("acl-mirror", "src-1", "eng")],
        most=50,
        ch=c,  # type: ignore[arg-type]
    ),
    # A binding's conversation's member list, as its chat source's copies hold it: a bot's
    # read under a group audience admits a copy only while it lies within the group.
    "conversation member lists": lambda c: knowledge_access_store.conversation_lists(
        "acme",
        "acl-mirror",
        "chat-1",
        "slack://T1/C1/",
        ch=c,  # type: ignore[arg-type]
    ),
    # The shared proven-query records a user erasure purges by their writer.
    "proven query rows": lambda c: steps_proven.proven_query_rows(
        "acme",
        ["ada"],
        ch=c,  # type: ignore[arg-type]
    ),
    # Of those, the keys another writer also wrote a version at, which the step leaves.
    "proven query shared keys": lambda c: steps_proven.shared_keys(
        "acme",
        ["ada"],
        {("team", "proven_query:orders:a:1")},
        ch=c,  # type: ignore[arg-type]
    ),
    "speaker erasure census": _speaker_census,
    "speaker people-field decisions": _speaker_people_fields,
    "speaker upstream person keys": _speaker_upstream_keys,
    "speaker kept decisions": _speaker_kept_decisions,
    "outbound screen term reads": _screen_term_reads,
    "speaker release runner": _speaker_release,
    "speaker selection": _speaker_selection,
    "speaker decisions below a head": _speaker_quoting_below,
    "speaker decisions step": _speaker_recorded_decisions,
    "speaker gone judgement": _speaker_gone_judgement,
    "speaker held addresses": _speaker_held_addresses,
    "speaker preview copy": _speaker_preview_copy,
    "speaker preview held": _speaker_preview_held,
    # The confirmation's reads of the preview record: a namespace's listed documents, and
    # the hashes of the ids the preview found by the person's stored identity, which the
    # stored scope and its keep-out entry take.
    "speaker prepare record": _speaker_prepare_record,
    "speaker prepare identified": lambda c: speaker_items.read_identified(
        "acme",
        "00000000-0000-0000-0000-000000000001",
        ["docs"],
        limit=21,
        ch=c,  # type: ignore[arg-type]
    ),
    # The person's code-host logins and the changes they authored, which decide the code
    # rows a person erasure strips and the decisions read back from them it purges.
    "speaker code logins": lambda c: speaker_code_rows.logins_of(
        "acme",
        ["docs"],
        {"a" * 64},
        prefix="p",
        ch=c,  # type: ignore[arg-type]
    ),
    "speaker authored changes": lambda c: speaker_code_rows.authored_changes(
        "acme",
        "docs",
        ["octo-ana"],
        after=0,
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    # The copies below a gone passage's head, which decide `erased` or `already_removed`.
    "speaker retained copies": lambda c: speaker_matches.retained_text(
        "acme",
        "docs",
        {"doc://acme/meetings/planning": (2, 2)},
        per=64,
        cap=100,
        total=1_000,
        ch=c,  # type: ignore[arg-type]
    ),
    # The mirror documents any stored version of which names the person, which decide what
    # a speaker saga purges in an included mirror and what its census counts there.
    "speaker mirror versions": lambda c: speaker_matches.named_in_any_version(
        "acme",
        "docs",
        prefix="p",
        hashes={"a" * 64},
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "speaker derived step": _speaker_derived_step,
    "speaker derived shadow step": _speaker_derived_shadow_step,
    "speaker outside judgement": _speaker_outside_judgement,
    "speaker derived gate": _speaker_derived_gate,
    "speaker per-item gate": _speaker_per_item_gate,
    "speaker derived release runners": _speaker_derived_release,
    # A mirror search's access sets, which decide the key ranges of the copy it reads; the
    # sets a write finds already written, which it then writes no row of; and a turn's
    # count, which decides the sets it deletes as holding no copy row.
    "access_sets.reader_sets": lambda c: mirror_ranges.reader_sets(
        "acme",
        ["acl-0123456789abcdef01234567"],
        ["anyone"],
        ch=c,  # type: ignore[arg-type]
    ),
    "knowledge.store.access_sets.ensure": lambda c: access_sets.ensure(
        "acme",
        "acl-0123456789abcdef01234567",
        {7: ["anyone"]},
        ch=c,  # type: ignore[arg-type]
    ),
    "knowledge.store.access_sets.refresh": _access_sets_count,
    "speaker added step": _speaker_added_step,
    "person export per-item added rows": _person_export_per_item_added,
    "hold release residue": _hold_release_residue,
    # The rows a person's removal erases, and the grants it revokes under each spelling in
    # any case (`person.remove`).
    "rows a person owns": lambda c: namespaces_repo.owned_by(
        "acme",
        ["ada", "ada@example.com"],
        ch=c,  # type: ignore[arg-type]
    ),
    "grant spellings of a person": lambda c: grants_store.grant_spellings_in_org(
        "acme",
        ["ada", "ada@example.com"],
        ch=c,  # type: ignore[arg-type]
    ),
    # The live grants a person's spellings fold onto, which decide the grants a reconciler
    # writes (`grants.resolve`).
    "grants a spelling folds onto": lambda c: grants_store.covering(
        "acme",
        "docs",
        ["ada@example.com"],
        held={"ada2@example.com": "ada"},
        ch=c,  # type: ignore[arg-type]
    ),
    # The reads of the legal holds an erasure works beside (`steps_held._read`), whose
    # answers say which documents and originals its steps keep. First the two at the
    # addresses of the held heads committed in Postgres and not yet published: where a
    # row of the user's is stored, and the originals the versions stored there name.
    "user rows at unpublished held heads": lambda c: steps_held._users_rows_at(
        "acme",
        ["legal"],
        ["ada"],
        [("legal", "doc://held")],
        owners={},
        ch=c,  # type: ignore[arg-type]
    ),
    "versions stored at unpublished held heads": lambda c: steps_held._stored_at(
        "acme",
        steps_held.Unpublished([("legal", "doc://held", "", "", "")], []),
        user=True,
        ch=c,  # type: ignore[arg-type]
    ),
    "held namespaces": lambda c: steps_held._holders("acme", ["legal"], ch=c),  # type: ignore[arg-type]
    "hold targets": lambda c: steps_held.held_sets("acme", ["legal"], owners={}, ch=c),  # type: ignore[arg-type]
    "held scope": lambda c: steps_held.held_scope(
        "acme",
        "user_id",
        "ada",
        user_id="ada",
        spellings=["ada"],
        holders=(["legal"], {}),
        ch=c,  # type: ignore[arg-type]
    ),
    "erasable pages beside a hold": _erasable_pages,
    "hold release keys": lambda c: steps_held.release_keys(
        "acme",
        "legal",
        ["doc://held"],
        ch=c,  # type: ignore[arg-type]
    ),
    # A user's runner also reads the user's uploads and jobs not yet stored as a version.
    "hold release keys of a user": lambda c: steps_held.release_keys(
        "acme",
        "legal",
        ["doc://held"],
        user_id="ada",
        ch=c,  # type: ignore[arg-type]
    ),
    "hold release vectors": lambda c: steps_held.released_have_vectors(
        "acme",
        "legal",
        ["doc://held"],
        ch=c,  # type: ignore[arg-type]
    ),
    # The originals a document purge keeps beside a hold, read next to its delete.
    "purge held originals": _held_originals,
    "purge held originals under postgres": _held_originals_under_postgres,
    # The statements a purge or a hold release picks its rows by, each a decision
    # statement in the store function that sends it, and the head tags a document purge's
    # hold check reads.
    "kept memory sessions": _sequential(
        lambda c: conflict_resolver.kept_session_ids(
            "org-a",
            "a",
            {"00000000-0000-0000-0000-000000000001": "a" * 64},
            ch=c,  # type: ignore[arg-type]
        ),
    ),
    "allowed memory pairs": _sequential(
        lambda c: conflicts.allowlisted_peers("org-a", "a", "limit", ch=c),  # type: ignore[arg-type]
    ),
    "allowed memory pair under lock": _sequential(
        lambda c: conflicts.allowed_pair(
            "org-a",
            "a",
            "limit",
            "threshold",
            ch=c,  # type: ignore[arg-type]
        ),
    ),
    "retired version purge candidates": _retired_purge_candidates,
    # An embedding rebuild's snapshot and publication: the retirements written under its label.
    "retirements carried to a label": lambda c: chunk_store.carry_retirements("m2", ch=c),  # type: ignore[arg-type]
    "old tombstone purge page": _tombstone_purge_page,
    "document purge hold check": _purge_hold_check,
    "hold release free records": _sequential(
        lambda c: document_removals.free_deferred(
            "org-a",
            "a",
            holds=held_params("org-a", ["a"], owners={}),
            after=("", ""),
            upto="g",
            limit=10,
            ch=c,  # type: ignore[arg-type]
        )
    ),
    "erasure release free waits": _sequential(
        lambda c: hold_waits.free_waiting_rows("org-a", "a", 10, ch=c)  # type: ignore[arg-type]
    ),
    # The statements a hold update or release counts what it lets run by, the two store
    # statements each a decision statement in the function that sends it, and the source
    # row of a group.
    "hold change deferred records": _hold_change_deferred_records,
    "hold change waiting erasures": _hold_change_waiting_erasures,
    "hold change source rows": _hold_change_source_rows,
    # The reads a hold release judges a group of free records by: the two registry reads
    # at sequential consistency, a read of the group's evaluator, and the source row read
    # a second time right before the group's privacy removal.
    "hold release source row": _hold_release_source_row,
    "hold release mirror namespace": _hold_release_mirror_namespace,
    "hold release evaluator reads": _hold_release_evaluator_reads,
    "hold release second judgement": _hold_release_second_judgement,
    # The count after a release's rebuild: an address with no vector left finishes its row.
    "erasure release vectors left": _sequential(
        lambda c: hold_waits.released_vectors_left(
            "org-a",
            "a",
            ["doc://held"],
            user_id="ada",
            ch=c,  # type: ignore[arg-type]
        )
    ),
    # The hold store's reads every deleting path asks, each a decision statement in the
    # hold read that asks it, and the check under a tombstone write, which calls them.
    "hold reads of a deleting path": _hold_reads_of_a_deleting_path,
    "tombstone hold check": _tombstone_hold_check,
    # The read by address beside a batch a source's pass rewrites or purges.
    "held documents by address": _held_documents_by_address,
    "erasure catalog walk": _catalog_walk,
    # The byte step of a user's erasure: its reads and counts decide the originals and the
    # rows deleted.
    "erasure byte step": _byte_step,
    "erasure own uploaded originals under postgres": _own_uploaded_originals,
    # The keys by which a row step of a user's erasure deletes the cached answers and
    # precedents that list its rows, which no census counts again.
    "erased user's row keys": lambda c: scope_reads.user_hit_keys(
        "summaries.tombstone",
        "acme",
        "ada",
        ch=c,  # type: ignore[arg-type]
    ),
    "erased user's copy keys": lambda c: steps_memory.user_copy_keys(
        "acme",
        "ada",
        ch=c,  # type: ignore[arg-type]
    ),
    "erasure wait rows": lambda c: hold_waits.waiting_addresses(
        "acme",
        "00000000-0000-0000-0000-000000000001",
        [("legal", "doc://held")],
        ch=c,  # type: ignore[arg-type]
    ),
    # A name rewrite after a completed erasure keeps the held heads this read answers.
    "held documents naming a user": lambda c: steps_living_documents.held_documents_naming_before(
        "acme",
        ["ada"],
        [("legal", "doc://held")],
        before=datetime(2026, 1, 1),
        ch=c,  # type: ignore[arg-type]
    ),
    # What a re-verify's count of the versions naming a user takes off: those at the
    # addresses its name rewrite keeps.
    "named versions at kept addresses": lambda c: steps_living_documents.count_document_people_at(
        "acme",
        ["ada"],
        [("legal", "doc://held")],
        before=datetime(2026, 1, 1),
        held={},
        ch=c,  # type: ignore[arg-type]
    ),
    # What a namespace erasure of a label namespace reaches and which of it its requester
    # may erase, then what its step erases and counts.
    "label reach plan": lambda c: label_reach.plan_detail("acme", ["ops"]),
    "label reached step": _label_reached_step,
    "label reached residue": _label_reached_residue,
    "label reached release runner": _label_reached_release,
    # The removal entries a reconcile stores in the restored summary, which decide whether
    # the rows carrying them read as written.
    "labels.carried_removals": lambda c: label_sets.carried_removals(),
    "directory spellings": lambda c: aliases.spellings("acme", "ada@example.com"),
    # The stored handles a subject revocation reaches beside its spellings.
    "subject revocation past the spellings read": _revocation_past_the_spellings_read,
    # The stored handle a person's label and a mail sender are written under.
    "account handle": lambda c: aliases.account_handle("acme", "Ada"),
    # The grants a widening's confirm hashes.
    "namespace grants": lambda c: direct_roles.namespace_grants("acme", "team"),
    # Whether a person or a group holds a grant on a trusted caller's ceiling (whoami).
    "ceiling people or groups granted": lambda c: (
        ceiling_access.namespaces_granted_to_people_or_groups("acme", ["team"])
    ),
    # A namespace's person grouping decides whether a facet count is refused.
    "person grouping": lambda c: namespaces_repo.person_grouping(
        "acme",
        ["team"],
        ch=c,  # type: ignore[arg-type]
    ),
    # A collection's per-item limits decide whether a clamped read serves its content.
    "per-item limits": lambda c: namespaces_repo.per_item_limits(
        "acme",
        ["team"],
        ch=c,  # type: ignore[arg-type]
    ),
    # Whether a name or an org holds rows decides whether a new owner may claim it.
    "name in use": lambda c: namespace_census.in_use(
        "acme",
        "team",
        ["loom.memory"],
        ch=c,  # type: ignore[arg-type]
    ),
    "org in use": lambda c: namespace_census.org_in_use("acme", ch=c),  # type: ignore[arg-type]
    # Whether a name is registered and who owns it, which a claim reads before the in-use
    # check: a sign-up's and a first write's, an auto-claim's, JIT's, a workload trust's,
    # the directory row the other paths read, and the org admin row JIT reads.
    "namespace registry row check": lambda c: namespace_rows.registered("acme", "team", ch=c),
    "JIT registry row": lambda c: _through(jit, jit.registry_row("acme", "team"), c),
    "JIT org admin row": lambda c: _through(org_admins, jit.admin_row_live("acme", "team"), c),
    "workload trust registry row": lambda c: _through(
        agents, agents._registry_row("acme", "bot-team"), c
    ),
    "org claim account check": lambda c: _through(
        namespace_rows, org_claims._account_exists("acme", "team"), c
    ),
    # What else a claim reads before it provisions: what holds the name, whether the email
    # has an account, JIT's accounts of the email, and whether the org has any row.
    "name held": _held_name,
    "sign-up email in use": lambda c: self_signup.email_in_use(c, "acme", "ada@example.com"),
    "JIT accounts of an email": lambda c: _through(
        jit, jit.accounts_naming("acme", "ada@example.com"), c
    ),
    "org registry rows": lambda c: identity_index.holds_registry_rows("acme"),
    # Whether an owner grant was ever written, which decides whether one is written over a
    # revoked one: a workload trust's and JIT's.
    "workload trust owner grant": lambda c: _through(
        agents, agents._granted("acme", "bot-team", "ada"), c
    ),
    "JIT owner grant": lambda c: _through(
        jit, jit._ever_granted("acme", {"namespace": "team", "owner": "ada"}), c
    ),
    # An org's own row, which decides its create, update, delete, claim and in-use check.
    "org row": lambda c: _through(local_orgs, local_orgs._read("acme"), c),
    "personal namespace owner": lambda c: personal_namespace.namespace_owner(c, "acme", "team"),
    "namespace directory row": lambda c: namespaces_repo.fetch_row(
        "acme",
        "team",
        ch=c,  # type: ignore[arg-type]
    ),
    # The bench names the collector erases with no recheck.
    "bench gc candidates": lambda c: namespace_census.bench_gc_candidates(
        idle_hours=24,
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    # The spellings naming a person, verified aliases too, whether one admits them, and the
    # check an alias write runs.
    "verified aliases": lambda c: aliases.verified_tie("acme", "ada", ch=c),
    "list's verified ties": _list_ties,
    "aliases a grant fold reads": _alias_holders,
    "alias admission": lambda c: alias_rows.admitted("acme", {("ada", "ada2@example.com")}, c),
    "alias claim check": lambda c: alias_rows.check(
        "acme", [AliasClaim("ada", "ada2@example.com", alias_rows.ADMIN, alias_rows.PENDING)]
    ),
    # The addresses a user erasure takes as the user's, which find the aliases it deletes.
    "erased user's alias addresses": lambda c: alias_rows.addresses_of(
        "acme", ["ada", "ada@example.com"], c
    ),
    # The accounts that hold each spelling of an erased user: which spellings name the user
    # and nobody else, and so match an entry of another caller's ledger row.
    "erased user's spelling holders": lambda c: alias_rows.holders_of(
        "acme", ["ada", "ada@example.com"], c
    ),
    # The whole entry list, as the ledger step of a user erasure asks for it.
    "erased user's entry list": _sequential(_entry_list),
    # The list each user step that selects by a spelling, the census and the export's
    # receipts select by.
    "erased user's spellings": _users_spellings,
    # The org identity source's directory: whose account a record's primary is, the
    # directory aliases a retirement picks and the re-read that keeps one changed since.
    "directory record persons": lambda c: alias_rows.persons_of("acme", ["ada@example.com"]),
    "directory aliases a retirement picks": lambda c: alias_rows.directory_aliases(
        "acme", after=("", ""), limit=10
    ),
    "directory alias removal re-read": _alias_removal_reread,
    # A person's entity records, which name every row the person erasure deletes, and the
    # counts of those rows left, which gate the records' delete and pass the census.
    "person entity plan": lambda c: entity_person_erasure.plan("acme", ["k"], user_id="ada"),
    "person entity rows left": lambda c: saga_steps.entity_person_residue("acme", ["k"], ["eng"]),
    "org deletion count": _org_deletion_count,
    "org deletion batch log count": _org_batch_logs_count,
    "repository add registry read": _repo_add_registry_read,
    "erased receipt markers": _receipt_marking,
    "provisioning decision": _provisioning_decision,
    "scim deactivation check": _scim_deactivation,
    # A person's consent to a bot, by bot and person and by its whole key, the consents a
    # disable revokes, and those an erasure revokes, the unended ones, before it deletes them.
    "delegation consent": lambda c: consent.live("acme", "helpdesk", "ada"),
    "delegation consent by key": lambda c: consent._by_key(
        "acme", consent.ConsentKey("helpdesk", "ada", "c" * 32)
    ),
    "a bot's unended consents": lambda c: consent.unended("acme", "helpdesk"),
    "erased user's consents": lambda c: steps_principals.matched_consents(
        "acme",
        CONSENT_PERSON,
        {"spellings": ["ada"]},
        unended=consent.UNENDED,
        ch=c,  # type: ignore[arg-type]
    ),
    # The consents a person lists, cut to their view, the orgs a deployment-wide credential
    # list reads them of, and the one a revoke names by its id.
    "delegation consent listing": lambda c: consent.listing(
        "acme", persons=["ada"], view=None, limit=10
    ),
    "orgs holding a live consent": lambda c: consent.live_orgs(),
    "delegation consent by id": lambda c: consent.by_id("acme", "c" * 32),
    # An org admin's group consents: the live one of a bot and group a set or a revoke
    # changes, the org's count a set caps, the ones that hold a person (and their opt-out)
    # an exchange, a person's listing and an opt-out read, and the admin's listing.
    "group consent of a bot and group": lambda c: consent.admin_live(
        "acme", "helpdesk", "support-team"
    ),
    "group consents of an org": lambda c: consent.admin_count("acme"),
    "group consents covering a person": _group_consents_covering,
    # A person's own consent that binds audiences, which refuses them a group consent's token.
    "delegation consent that binds audiences": lambda c: consent.binding_consent(
        "acme", "helpdesk", ["ada", "user:ada"]
    ),
    "group consent listing": lambda c: consent.admin_listing("acme", view=None, limit=10),
    # The namespaces whose vector index an erasure drops: those holding a row of the
    # user, and the namespace of an erased session when its conversation graph holds a turn.
    # Then the partitions of those namespaces it drops.
    "erased user's index namespaces": lambda c: steps_index_vectors.namespaces_of_user(
        "acme",
        "ada",
        table="loom.conversations_hnsw",
        ch=c,  # type: ignore[arg-type]
    ),
    "erased namespaces' index partitions": lambda c: steps_index_vectors.drop_index_by_namespace(
        "acme",
        ["team"],
        table="loom.conversations_hnsw",
        ch=c,  # type: ignore[arg-type]
    ),
    "erased session's graph turns": lambda c: steps_index_vectors.holds_session_turns(
        "acme",
        "team",
        "s-1",
        ch=c,  # type: ignore[arg-type]
    ),
    # The namespaces an erasure that stopped before its drop asked to drop, which a user
    # or session erasure drops too, and the class state a user erasure marks them by.
    "erasure's pending index drops": lambda c: index_state.pending_drops(
        CLASS_INDEXES["conversations"], "acme"
    ),
    "erased user's search traces": _user_search_traces,
    "erased user's conversation index marks": _conversation_marks,
    "revocation refresh": lambda c: revocation.refresh(),
    "revocation keyed read": lambda c: revocation._read_revocations(["ada-token"]),
    "revocation outright read": lambda c: revocation.revoked_outright("ada-token"),
    "grant load": lambda c: grant_cache._load(("acme", "ada@example.com"), None, None),
    # The removal entries that decide which labelled rows a read hides.
    "label removals": lambda c: _load_removals("acme"),
    # Whether the org holds a label set: a keyed call's refusal row keeps its arguments
    # where it holds none and no removal entry.
    "label sets held": lambda c: _load_any_set("acme"),
    "restricted namespaces of an org": lambda c: _restricted_rows(
        lambda: namespace_classification.restricted_set("acme")
    ),
    "restricted namespaces of several orgs": lambda c: _restricted_rows(
        lambda: namespace_classification.restricted_sets(["acme", "globex"])
    ),
    "namespace kinds and soft-deleted namespaces of an org": _directory_rows,
    # `loom sql-access grant` refuses a scope that names one of them.
    "restricted namespaces a SQL grant refuses": lambda c: sql_access_store.restricted(
        "acme",
        ch=c,  # type: ignore[arg-type]
    ),
    # Whether a mirror is live, which sets the latch: the boot's registry read, and the
    # reconcile's read of the documents after a Postgres restore.
    "mirror registry at boot": lambda c: knowledge_mirrors.any_registered(ch=c),  # type: ignore[arg-type]
    "mirror documents after a restore": _mirror_documents_after_restore,
    "mirror permission check": _mirror_check,
    "mirror recheck row read": _mirror_confirm,
    "mirror access set admission": _mirror_admission,
    "fresh read access check": _fresh_access_check,
    # Whether an address a bot mapping names is a person's, which drops it from what the bot
    # reads, and the uncached check that refuses a mapping adding one.
    "mapped person check": lambda c: reader_identity.check_persons("acme", ["desk@example.com"]),
    "mapping person refusal": lambda c: source_ops._refuse_persons(
        "acme", {"desk": ("user:desk@example.com", "group:support")}
    ),
    "access explanation": _access_explanation,
    "link check": _link_check,
    "retirement page": lambda c: source_retirements.page(("", ""), ch=c),  # type: ignore[arg-type]
    "identity stream group retirement": lambda c: identity_groups.older_than(
        "acme",
        "acl-mirror",
        "s1",
        datetime(2026, 1, 1, tzinfo=UTC),
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "identity stream over-cap presence": lambda c: identity_groups.holds_cap(
        "acme",
        "acl-mirror",
        "s1",
        ch=c,  # type: ignore[arg-type]
    ),
    "identity stream over-cap count": lambda c: identity_groups.over_cap_members(
        "acme",
        "acl-mirror",
        "s1",
        cap=2,
        bound=10,
        ch=c,  # type: ignore[arg-type]
    ),
    # The upstream groups a reader's principals carry for a content shard's head check.
    "reader's upstream groups": lambda c: identity_groups.groups_naming(
        "acme",
        ["ana@example.com"],
        ch=c,  # type: ignore[arg-type]
    ),
    "retirement pending": lambda c: source_retirements.pending(_ITEM, ch=c),  # type: ignore[arg-type]
    "withheld sources": _withheld_sources,
    # The tags that say whether an address a read holds is a withheld source's document.
    "withheld tags": lambda c: copy_freshness.kept(
        Withheld(org="acme", tagged=frozenset({("team", "source:wiki")})),
        "acme",
        "team",
        ["kb/notes.md"],
        ch=c,
    ),
    # The same under a reader's scope that leaves a row out: the tags of the names whose
    # heads that scope admits (`documents.served_tags`).
    "withheld tags under a label scope": lambda c: copy_freshness.kept(
        Withheld(org="acme", tagged=frozenset({("team", "source:wiki")})),
        "acme",
        "team",
        ["kb/notes.md"],
        scope=LabelScope(targets=("team",), unheld={"team": ("ops#0:default_label",)}),
        ch=c,
    ),
    # A tracker binding's statement over Loom's store while a native withhold applies in a
    # read namespace (`ReadScope.decides`): what it leaves out decides what the caller reads.
    "tracker statement under a native withhold": lambda c: loom_gate.query_rows(
        "SELECT 1",
        {},
        scope=ReadScope("d", ("team",), decides=True),
        tag="items",
        max_execution_s=1.0,
        query_settings=None,
    ),
    "revocation entries": lambda c: revocation_queue.of_sources(
        "acme",
        "docs",
        ["s1"],
        ch=c,  # type: ignore[arg-type]
    ),
    "revocation pending page": lambda c: revocation_queue.pending_page(("", "", ""), ch=c),  # type: ignore[arg-type]
    "revocation receipt lookup": lambda c: revocation_queue.receipt_filed(_REVOCATION, ch=c),  # type: ignore[arg-type]
    # The walk that decides which copies a revocation purge removes, the residue counts
    # that decide it is done, and the addresses whose read receipts its finish deletes.
    "revocation copy walk": lambda c: source_store.sync_copies(
        "acme",
        "docs",
        tag="source-id:s1",
        since=datetime(1970, 1, 1, tzinfo=UTC),
        live=True,
        after="",
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "removal state counts": lambda c: document_removals.state_counts(
        "acme",
        "docs",
        cause="credential_revoked",
        source_name="notes",
        since=_REVOCATION.learned_at,
        ch=c,  # type: ignore[arg-type]
    ),
    # The follow candidates of a source governance holds over the absent share.
    "open follow candidates": lambda c: document_removals.count_candidates(
        "acme",
        "docs",
        cause="store_deleted",
        change_id="follow_store:11111111-2222-4333-8444-000000000001",
        source_name="calls",
        ch=c,  # type: ignore[arg-type]
    ),
    "deferring holds": lambda c: document_removals.deferring_holds(
        "acme",
        "docs",
        cause="credential_revoked",
        source_name="notes",
        since=_REVOCATION.learned_at,
        ch=c,  # type: ignore[arg-type]
    ),
    # The heads that keep a namespace document's recalled receipts at a mirror copy's
    # answered address.
    "revocation registry heads": lambda c: revocation_purge._answered_alone(
        "acme", "docs", ["drive/a#s1"]
    ),
    # The mode that queues and walks a revocation purge, the sync state that cancels one
    # or keeps a released copy, and the done entries whose released copies' receipts go.
    "revocation mode read": lambda c: revocation_purge.rolling_ids([_ASSIGNED]),
    "revocation read again": lambda c: revocation_purge._read_again_at(_ASSIGNED),
    "released revocation verdicts": lambda c: revocation_purge.revoked_verdicts(_ASSIGNED, []),
    "revocation held page": lambda c: revocation_queue.held_page(("", "", ""), ch=c),  # type: ignore[arg-type]
    "revocation receipt addresses": lambda c: document_removals.source_addresses(
        "acme",
        "docs",
        cause="credential_revoked",
        source_name="notes",
        since=_REVOCATION.learned_at,
        after="",
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    # The probe that sends a done entry's counts and receipt deletes after a release.
    "revocation release probe": lambda c: document_removals.changed_since(
        "acme",
        ["docs"],
        cause="credential_revoked",
        source_name="notes",
        since=_REVOCATION.learned_at,
        ch=c,  # type: ignore[arg-type]
    ),
    # The purged records that decide which restored heads a reconcile deletes or leaves
    # unpublished, which claimed deliveries a publication sends, and which heads still
    # owed a read of a namespace's own document serves.
    "purged removal records": lambda c: document_removals.purges(
        [("acme", "docs", "a" * 64)],
        ch=c,  # type: ignore[arg-type]
    ),
    # Whether ClickHouse holds a row at or above a head committed before a purge: a row
    # the read misses makes a published head the head of a purged document.
    "heads a purged record matches by time": lambda c: restore_reconcile._unpublished(
        c, {("acme", "docs", "kb://a"): 3}
    ),
    "retirement switches": lambda c: switched_in(  # type: ignore[arg-type]
        "acme", ["docs", "wiki"], limit=5, ch=c
    ),
    # The registry rows a namespace erasure writes retired, on ClickHouse and in the
    # ClickHouse leg under Postgres.
    "retired mapped sources": lambda c: source_store.retire_mapped("acme", ["docs"], ch=c),  # type: ignore[arg-type]
    "retired frozen sources": lambda c: source_store.retire_frozen("acme", ["docs"], ch=c),  # type: ignore[arg-type]
    "removal copy page": lambda c: source_governance.stored_addresses(
        "acme",
        "docs",
        "s1",
        after="",
        page=500,
        ch=c,  # type: ignore[arg-type]
    ),
    "restorable copy page": lambda c: source_store.sync_copies(
        "acme",
        "docs",
        tag="source:notes",
        since=datetime(2026, 1, 1),
        after="",
        limit=500,
        ch=c,  # type: ignore[arg-type]
    ),
    # Over MCP, an assignment keeps the profile digest its source holds, or is refused:
    # checked before admission, and again under the sources lease.
    "assigned digest a person binds": lambda c: assigned_sources.assign_person_fields(_ASSIGNMENT),
    "assigned digest under the lease": _assignment_bound_under_lease,
    "removal change read": lambda c: source_controls.removal_change_of(
        "acme",
        "docs",
        "notes",
        "s1",
        ch=c,  # type: ignore[arg-type]
    ),
    "idempotency replay": lambda c: idempotency._stored("key-1"),
    "turn key marker read": lambda c: idempotency.read_marker(
        idempotency.Scope(key="key-1", org="acme", subject="alice")
    ),
    # What a retry replays once the switch hands the authority to Postgres.
    "authority switch idempotency copy": lambda c: authority_switch._copy_idempotency(c, None),
    "transcription quota read": lambda c: transcribed_audio.seconds_today(
        "acme",
        "docs",
        operation="worker.knowledge_transcribe",
        private=False,
        ch=c,  # type: ignore[arg-type]
    ),
    "control state read": lambda c: control_state.KeeperControlState(c).read("f:k"),
    "control state prefix read": lambda c: control_state.KeeperControlState(c).read_prefix("f:"),
    # A reconcile after a Postgres restore ends a transfer by this read.
    "transfer org index": lambda c: instance_transfers.indexed_orgs(["t-1"], ch=c),  # type: ignore[arg-type]
    # Whether an absorb not landed brings an org, which refuses an import into it and an
    # org created under its name.
    "unlanded absorbs": lambda c: absorbs_here.unlanded(c, ["acme"]),
    # Whether a derived shadow holds deletion refusals an export would leave behind.
    "export shadow probe": lambda c: instance_export.refuse_shadow_refusals(c, {"acme": ["n"]}),
    "archive import job": lambda c: archive_imports.job("acme", "docs", "chat", _JOB, ch=c),  # type: ignore[arg-type]
    "archive import jobs of a source": lambda c: archive_imports.jobs_of(
        "acme",
        "docs",
        "chat",
        ch=c,  # type: ignore[arg-type]
    ),
    "archive import jobs of an org": lambda c: archive_imports.active_in_org("acme", ch=c),  # type: ignore[arg-type]
    # Where a preview resumes, and whether it starts over.
    "archive import index": lambda c: archive_imports.index_of("acme", "docs", "chat", _JOB, ch=c),  # type: ignore[arg-type]
    # Whether a preview stops for a person's cancel.
    "archive import cancel": lambda c: archive_imports.cancel_requested(
        "acme",
        "docs",
        "chat",
        _JOB,
        ch=c,  # type: ignore[arg-type]
    ),
    "archive import copies": lambda c: archive_imports.import_copies(
        "acme",
        "docs",
        "chat://acme/",
        "src:chat",
        _JOB,
        after="",
        ch=c,  # type: ignore[arg-type]
    ),
    # What an undo counts, and the removals its end counts again.
    "archive import undo count": lambda c: _aggregate(
        c,
        lambda: archive_imports.undo_figures(
            "acme",
            "docs",
            "chat://acme/",
            "src:chat",
            _JOB,
            b"",
            ch=c,  # type: ignore[arg-type]
        ),
    ),
    "archive import undo removals": lambda c: _aggregate(
        c,
        lambda: archive_imports.removed_since(
            "acme",
            "docs",
            "chat://acme/",
            "src:chat",
            _JOB,
            datetime(2026, 1, 1, tzinfo=UTC),
            ch=c,  # type: ignore[arg-type]
        ),
    ),
    "source copies": lambda c: source_store.every_copy("acme", "docs", "source:notes", ch=c),  # type: ignore[arg-type]
    "source copies at addresses": lambda c: source_store.revisions_at(
        "acme",
        "docs",
        "source:notes",
        ["kb://acme/notes.md"],
        ch=c,  # type: ignore[arg-type]
    ),
    "source addresses another writer wrote": lambda c: source_store.written_by_others(
        "acme",
        "docs",
        "source:notes",
        ["kb://acme/notes.md"],
        ch=c,  # type: ignore[arg-type]
    ),
    "rolling source addresses past their age": lambda c: rolling_store.stale_addresses(
        "acme",
        "docs",
        "source:notes",
        stale_before=datetime(2026, 1, 1),
        after="",
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    # Which uploads of a worker's batch are written, and which answer unchanged.
    "documents at a batch's addresses": lambda c: source_store.documents_at(
        "acme",
        "docs",
        ["kb://acme/notes.md"],
        ch=c,  # type: ignore[arg-type]
    ),
    # Whether a put's document is held, which decides whether the first-run window keeps
    # it out.
    "copy a put's window reads": lambda c: source_worker_turns.holds_copy(
        _ASSIGNED, "docs", "kb://acme/notes.md", "page-1"
    ),
    "source revalidation page": lambda c: source_store.revalidation_page(
        "acme",
        "docs",
        "source:notes",
        "",
        500,
        ch=c,  # type: ignore[arg-type]
    ),
    # The partition groups a worker source's absent documents are judged in, and the group
    # of each copy a commit reports absent.
    "source documents by partition": lambda c: source_store.count_assigned_documents_by_partition(
        "acme",
        "docs",
        "s1",
        besides="",
        limit=257,
        ch=c,  # type: ignore[arg-type]
    ),
    "partitions of reported copies": lambda c: source_store.assigned_partitions(
        "acme",
        "docs",
        "s1",
        ["kb://acme/notes.md"],
        ch=c,  # type: ignore[arg-type]
    ),
    "source document count": lambda c: source_store.count_documents(
        "acme", "docs", "source:notes", ch=c
    ),  # type: ignore[arg-type]
    "source item count": lambda c: source_store.count_items("acme", "docs", "source:pages", ch=c),  # type: ignore[arg-type]
    # The summaries a recording turn retires, and those a transcript's removal takes.
    "summaries whose transcript is gone": lambda c: source_store.summary_orphans(
        "acme",
        "docs",
        "source:calls",
        limit=500,
        ch=c,  # type: ignore[arg-type]
    ),
    "summaries behind their transcript": lambda c: source_store.summaries_moved(
        "acme",
        "docs",
        "source:calls",
        after=(datetime(2026, 12, 1, 10, tzinfo=UTC), "https://api.example.com/v2/meetings/m1"),
        limit=100,
        ch=c,  # type: ignore[arg-type]
    ),
    "summaries stored without their link": lambda c: source_store.summaries_unlinked(
        "acme",
        "docs",
        "source:calls",
        after="",
        limit=100,
        ch=c,  # type: ignore[arg-type]
    ),
    "a stored transcript's map a summary is judged on": lambda c: recording_summaries._stored_maps(
        "acme", [("docs", "https://api.example.com/v2/meetings/m1/recordings", 1)]
    ),
    "summaries a transcript's removal takes": lambda c: removals_app._summaries_of(
        "acme", "docs", _CALLS, ["https://api.example.com/v2/meetings/m1/recordings"]
    ),
    "a stored transcript's turns an erasure took out": lambda c: recording_summaries._lost_turns(
        _CALLS, "https://api.example.com/v2/meetings/m1/recordings", _REMOVED_TURN
    ),
    "source container counts": lambda c: source_store.container_counts(
        "acme", "docs", "source:tracker", ch=c
    ),  # type: ignore[arg-type]
    "source addresses in containers": lambda c: source_store.addresses_in(
        "acme",
        "docs",
        "source:tracker",
        ["team-1"],
        limit=1000,
        ch=c,  # type: ignore[arg-type]
    ),
    "keyed revision replay": lambda c: history.revision_by_client_op(_HEAD, "key-1", since=0, ch=c),  # type: ignore[arg-type]
    # The stored versions a namespace restore matches its payload rows to.
    "restored versions": lambda c: history.find_history_targets(
        "acme",
        [("00000000-0000-0000-0000-000000000001", 7, 7)],
        ch=c,  # type: ignore[arg-type]
    ),
    "live source head": lambda c: live_sources.head("acme", "team", "events", ch=c),  # type: ignore[arg-type]
    "live source count": lambda c: live_sources.count_namespace("acme", "team", ch=c),  # type: ignore[arg-type]
    # The hosts the outbound host check lists for an org's live calls.
    "live approved hosts": lambda c: live_sources.approved_hosts(ch=c),  # type: ignore[arg-type]
    # What an approval activates, and which operations and card texts a caller is shown.
    "live spec rows": lambda c: live_specs.rows("acme", "team", "events", _SPEC, ch=c),  # type: ignore[arg-type]
    "live active operations": lambda c: live_specs.active_operations(
        "acme",
        [("team", "events", _SPEC)],
        ch=c,  # type: ignore[arg-type]
    ),
    "live spec headers": lambda c: live_specs.headers(
        "acme",
        [("team", "events", _SPEC)],
        ch=c,  # type: ignore[arg-type]
    ),
    # The stored schema cards of a live source, which decide the cards a run writes and
    # retires, and those a remove retires.
    "live schema card page": lambda c: documents.fields_under(
        "acme",
        "team",
        "live-card:events:",
        "",
        500,
        ch=c,  # type: ignore[arg-type]
    ),
    # The operation row a probe write carries forward.
    "live operation row": lambda c: live_specs.op_row(
        "acme", "team", "events", _SPEC, "errors", ch=c
    ),  # type: ignore[arg-type]
    # The pending spec a namespace admin reviews before approving it.
    "live spec keyed rows": lambda c: live_specs.keyed_rows(
        "acme",
        [("team", "events", _SPEC)],
        ch=c,  # type: ignore[arg-type]
    ),
    # Which entity catalogues run, and which ones no approved spec declares any more.
    "live approved catalogues": lambda c: live_specs.approved_catalogues(ch=c),  # type: ignore[arg-type]
    # The state an entity catalogue's commit, failure or removal rewrites.
    "entity catalogue state": lambda c: entity_catalog_state.read_state(
        "acme", "team", "events:services", ch=c
    ),  # type: ignore[arg-type]
    # Which stored pages of a cut live result a caller is served, and whether the org may
    # store another.
    "live handle pages": lambda c: live_handles.pages("acme", _HANDLE, "p" * 64, 0, 1000, ch=c),  # type: ignore[arg-type]
    "live handle rows": lambda c: live_handles.page_rows("acme", _HANDLE, "p" * 64, [0], ch=c),  # type: ignore[arg-type]
    "live handle head": lambda c: live_handles.head("acme", _HANDLE, 900, ch=c),  # type: ignore[arg-type]
    "live handle org bytes": lambda c: live_handles.org_bytes("acme", ch=c),  # type: ignore[arg-type]
    # What a reduction of a handle reads: which namespaces hold its pages, and its groups.
    "live handle meta": lambda c: live_handles.meta_rows("acme", _HANDLE, "p" * 64, ch=c),  # type: ignore[arg-type]
    "live handle reduction": lambda c: live_handles.reduce_rows(
        _REDUCTION,
        org="acme",
        namespaces=["team"],
        handle_id=_HANDLE,
        principal="p" * 64,
        max_execution_s=30,
        max_bytes=1 << 20,
        ch=c,  # type: ignore[arg-type]
    ),
    # A document write lets a value back into its text by a person's decision, and keeps
    # the held rows whose placeholders its text still holds.
    "held value decisions": lambda c: held_items.decisions_for(
        "acme",
        "docs",
        ["kb://acme/notes.md"],
        scope=LabelScope(targets=("docs",)),
        ch=c,  # type: ignore[arg-type]
    ),
    "held values a text keeps": lambda c: held_items.held_by_ref(
        "acme",
        "docs",
        "kb://acme/notes.md",
        ["0123abcd"],
        scope=LabelScope(targets=("docs",)),
        ch=c,  # type: ignore[arg-type]
    ),
    # A delete of documents rows writes each address's label head again from what is left,
    # or deletes it: the heads decide which held values a reader is shown.
    "label heads a delete writes again": lambda c: document_label_heads.refresh(
        "acme",
        "docs",
        ["kb://acme/notes.md"],
        ch=c,  # type: ignore[arg-type]
    ),
    # The label heads an erasure left without their step: the answer is what is erased.
    "label heads an erasure left": lambda c: steps_memory.label_heads_left(
        "acme",
        "user_id",
        "alice",
        before=_HEADS_CENSUS,
        ch=c,  # type: ignore[arg-type]
    ),
    # Their delete binds the rows that stay, or pages the keys of the rows left.
    "label heads an erasure left, deleted": lambda c: steps_memory.delete_label_heads_left(
        "acme",
        "namespace",
        ["docs"],
        before=_HEADS_CENSUS,
        ch=c,  # type: ignore[arg-type]
    ),
    "label heads an erasure left, deleted a page at a time": _label_heads_left_paged,
    # The hold waits whose release finished since: the addresses whose heads it checks.
    "hold waits released since": lambda c: hold_waits.released_since(
        datetime(2026, 1, 2),
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    # The label heads a release left at those addresses, counted, then deleted.
    "label heads a release left": lambda c: steps_memory.label_heads_left_at(
        "acme",
        "docs",
        ["kb://acme/notes.md"],
        user_id="alice",
        ch=c,  # type: ignore[arg-type]
    ),
    "label heads a release left, deleted": _label_heads_released_deleted,
    # The fill copies what the heads do not hold yet, and its marker records the copy done.
    "label heads a fill copies": _label_heads_fill,
    # A write that does not land puts these back; a move copies these where it goes.
    "held rows a write replaces": lambda c: held_items.stored_rows(
        "acme",
        "docs",
        [("kb://acme/notes.md", "0123abcd")],
        ch=c,  # type: ignore[arg-type]
    ),
    "held rows a move copies": lambda c: held_items.rows_of(
        "acme",
        "docs",
        "kb://acme/notes.md",
        document=SimpleNamespace(label_set_id=0, reach_removed=[], revision=1, content=""),  # type: ignore[arg-type]
        ch=c,  # type: ignore[arg-type]
    ),
    # A relabel in place moves the document's held rows, and their decisions, to its label.
    "held rows a relabel moves": lambda c: held_items.relabel(
        "acme",
        "docs",
        "kb://acme/notes.md",
        was={},
        label={"label_set_id": 7, "reach_removed": []},
        ch=c,  # type: ignore[arg-type]
    ),
    # A namespace admin releases or purges the held row this answers, and a purge keeps
    # the document's decisions these read.
    "held item an admin decides": lambda c: held_items.item(
        "acme",
        "docs",
        "wiki",
        "0123456789abcdef01234567",
        ch=c,  # type: ignore[arg-type]
    ),
    "held decisions a purge keeps": lambda c: held_items.carry_decisions(
        "acme",
        "docs",
        {"kb://acme/notes.md": 3},
        ch=c,  # type: ignore[arg-type]
    ),
    # A person erasure judges each decision by these two.
    "decision version read": lambda c: decision_versions_read.versions(
        "acme", "team", ["decision:" + "a" * 32], with_proposals=True
    ),
    "decision people read": lambda c: decision_people_read.naming(
        "acme", ["team"], ["k1"], limit=10
    ),
    # A source's removal, a refused one's records, a deleted item's retraction and a
    # decision's lineage erase choose the link rows they retract, delete or leave to
    # derive again.
    "removed source's link retraction": lambda c: item_links.retract_source_rows(
        "acme",
        "docs",
        "notes",
        ("field:",),
        actor="ops@example.com",
        now_ns=1,
        links_per_item=2_000,
        ch=c,  # type: ignore[arg-type]
    ),
    "refused removal's records marked pending": lambda c: item_links.mark_source_pending(
        "acme",
        "docs",
        "notes",
        actor="ops@example.com",
        now_ns=1,
        ch=c,  # type: ignore[arg-type]
    ),
    "deleted item's link retraction": _deleted_item_retraction,
    # What a removed source's, and a stopped inline version's, audit retirement lists is
    # what stops counting toward a verdict.
    "removed source's audit retirement": lambda c: retire_audit_sources(
        "acme",
        "docs",
        ["notes"],
        ch=c,  # type: ignore[arg-type]
    ),
    "stopped inline version's audit retirement": lambda c: retire_audit_versions(
        "acme",
        "docs",
        "notes",
        [("ticket_refs", 2)],
        ch=c,  # type: ignore[arg-type]
    ),
    # A finding's two writers assert and retract by the record's head and the owner's
    # links they read under the finding's lease.
    "finding record write": _finding_record_written,
    "finding confirmation": _finding_confirmation,
    "decision lineage erase": _lineage_erase,
    # A link to a decision or a version is served only while the decision stands, and a
    # purge sends the set of each decision whose link names the purged one.
    "decision link ends": lambda c: decision_ends.resolve(
        "acme",
        ["team"],
        [
            decision_address("team", _DECISION[4]),
            decision_address("team", _DECISION[4], "00000000-0000-0000-0000-0000000000a1"),
        ],
    ),
    # A decision's lineage link set tombstones, and with `erase` deletes, what these leave
    # out; a run compares again what the source runs no link to; the link scopes decide
    # whose decisions a mining reads and where its links are written.
    "decision lineage set": _lineage_set,
    "decisions a source runs no link to": _unlinked,
    "decision link scopes": _link_scopes,
    "decision lineage holders": lambda c: item_links_read.lineage_holders(
        "acme", decision_address("team", _DECISION[4])
    ),
    # The sources retired in the last day are those the governance pass may retract.
    "sources retired since": lambda c: source_store.retired_since(
        datetime(2026, 1, 1, tzinfo=UTC),
        ch=c,  # type: ignore[arg-type]
    ),
    # Of those, the ones whose sync state holds an open removal mark are retracted: the
    # pass reads the marks, and reads them again under each source's turn lease.
    "retired sources' removal marks": lambda c: source_store.read_removal_marks(
        "acme",
        {("docs", "notes"): "src_1"},
        ch=c,  # type: ignore[arg-type]
    ),
    # Whether a source removed in the last day still holds items decides its retraction.
    "retired source's held items": lambda c: item_links.holds_items(
        "acme",
        "docs",
        "notes",
        ch=c,  # type: ignore[arg-type]
    ),
    # The link target check's erasure fence keeps a check row only while this read finds
    # its link.
    "link target check fence": lambda c: link_checks.linked_keys(
        "acme",
        "docs",
        [("kb://acme/notes.md", "stated:text", "mentions", 1, 2)],
        ch=c,  # type: ignore[arg-type]
    ),
    # Which version of a composite read serves, and what a change of one writes.
    "composite read versions": lambda c: composite_store.rows("acme", "eng", "blocker_fixes"),
    "composite read serving": lambda c: composite_store.serving("acme", ["eng"], cap=10),
    "composite read listing": lambda c: composite_store.listing(
        "acme", "eng", name="", states=["approved"], cap=10
    ),
    "composite read names": lambda c: composite_store.names("acme", "eng"),
    # The owners of a kind's keys decide which records an origin may write.
    "entity record owners": lambda c: entity_records.owners(
        "acme",
        "team",
        "service",
        ["billing"],
        ch=c,  # type: ignore[arg-type]
    ),
    # A key-ordered page of an origin's live records decides what a catalogue's snapshot
    # retires; the whole rows of the keys it retires decide what each retired version
    # copies; the keys retired before the history window decide what is deleted; and
    # whether any retired record is left decides that a removed catalogue is done.
    "entity records of an origin": lambda c: entity_records.live_of_origin(
        "acme",
        "team",
        "service",
        "catalog:directory/services",
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "entity records retired": lambda c: entity_records.retire(
        "acme",
        "team",
        "service",
        "catalog:directory/services",
        ["billing"],
        datetime(2026, 1, 1),
        ch=c,  # type: ignore[arg-type]
    ),
    "entity records expired": lambda c: entity_records.expired(
        "acme",
        "team",
        "service",
        "catalog:directory/services",
        history_days=180,
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "entity records retired left": lambda c: entity_records.retired_left(
        "acme",
        "team",
        "service",
        "catalog:directory/services",
        ch=c,  # type: ignore[arg-type]
    ),
    # The gate's label step decides every request on the first; a label check on the second.
    "namespace label settings": lambda c: load_label_settings("acme"),
    "namespace incarnations": lambda c: namespace_labels._incarnations("acme", ["team"]),
    # Which repositories an audience reads, the rows a writer of them compares and
    # replaces, and whether a configuration change is audited already.
    "repository audience grants": lambda c: code_repo_audience.load_org("acme"),
    "repository audience rows": lambda c: code_repo_audience.read_many("acme", ["code-app"]),
    # Whether the org's grants to `public` serve: every public grant's reach, a grant to it
    # and the switch's own answer read it.
    "public grants switch": lambda c: public_grants.row("acme"),
    "repository audience change audited": lambda c: code_repo_audience.change_audited(
        "acme", "code-app", "code.repo.audience_grants", "c" * 64
    ),
    # The rows the retirement scan retires for files the index no longer holds, or holds
    # past the size cap.
    "code index orphan rows": _code_orphan_reads,
    "embedded preview inventory": lambda c: preview_parts.inventory(CodeRepo()._ch),
    "embedded preview symbol vote": lambda c: preview_rows.vote_names(
        CodeRepo()._ch, "acme", "code-app"
    ),
    "fuzzy symbol vote": lambda c: CodeRepo().symbols_fuzzy(
        "acme", "code-app", "quota", vote_only=True
    ),
    # The oldest replay start of a restorable backup decides which journal keys go.
    "journal keys a backup still needs": lambda c: backup_points.oldest_replay_start(
        730,
        ch=c,  # type: ignore[arg-type]
    ),
    # A journal replay writes a restrictive change again by the restored head it reads.
    "journal replay head": lambda c: governance_replay.heads(
        "loom.service_accounts",
        [{"org": "acme", "name": "ci"}],
        ch=c,
    ),
    # A restore writes the audit event of a lost widening change this read does not find.
    "restore widening events written": lambda c: journal_widening.written(
        "0123456789abcdef:",
        ["acme"],
        datetime(2026, 1, 1),
        ch=c,
    ),
    # A restore files a lost widening change's event on its org, naming no namespace, when
    # this read does not find its namespace.
    "restore widening namespaces": lambda c: journal_widening.restored_namespaces(
        [
            Opened(
                seq=1,
                record_id="r-1",
                kind="namespace_grants",
                org="acme",
                namespace="team",
                committed_at=datetime(2026, 1, 1),
                doc={"filed_on": "namespace"},
            )
        ],
        ch=c,
    ),
    "clustered copies an erasure re-centres": _erasure_recentre,
    "clustered copies a user erasure re-centres whole": _clustered_of,
    "clusters a purge records": _purge_record,
    # A copy under the clusters lease deletes the copies of the rows these miss.
    "copy rows a rewrite batch still finds": lambda c: vector_copy.held_keys(
        "acme",
        "team",
        model="m1",
        keys=[(1, 2, "doc://acme/a", 0, 1)],
        ch=c,  # type: ignore[arg-type]
    ),
    "split copies whose rows a purge took": lambda c: vector_copy.unheld_copies(
        "acme",
        "team",
        model="m1",
        cid=2,
        to=5,
        ch=c,  # type: ignore[arg-type]
    ),
    # The field class declarations decide which values a read masks.
    "field class declarations": lambda c: field_class_store.declarations(
        "acme",
        ch=c,  # type: ignore[arg-type]
    ),
    "values an item holds under a hidden field": lambda c: field_class_store.item_values(
        "acme",
        [("docs", "kb://acme/notes.md")],
        [("docs", "customer")],
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "grant field classes carried over": _grant_class_carry,
    "the owner of a mirror a classed read touches": _mirror_owner_of_a_classed_read,
    # The org identity source: which source is designated, and which removed one still
    # holds evidence to retire.
    "org identity source": lambda c: source_store.org_identity_sources(
        "acme",
        limit=8,
        ch=c,  # type: ignore[arg-type]
    ),
    "removed org identity sources": lambda c: source_store.retired_org_identity_sources(
        limit=8,
        ch=c,  # type: ignore[arg-type]
    ),
    # A turn's keep-out read, the address lookup and an evidence read by address.
    "erased directory addresses": lambda c: org_identity_store.erased(
        "acme",
        ["h1"],
        ch=c,  # type: ignore[arg-type]
    ),
    "known directory addresses": lambda c: org_identity_store.known(
        "acme",
        ["h1"],
        ch=c,  # type: ignore[arg-type]
    ),
    "directory groups by address": lambda c: org_identity_store.groups_by_email(
        "acme",
        ["eng@example.com"],
        ch=c,  # type: ignore[arg-type]
    ),
    # What a turn's flattening reads, and what a retirement or an erasure rewrites.
    "directory groups a turn listed": lambda c: org_identity_store.turn_groups(
        "acme",
        datetime(2026, 1, 1, tzinfo=UTC),
        ch=c,  # type: ignore[arg-type]
    ),
    "directory groups' own members": lambda c: org_identity_store.direct_members(
        "acme",
        ["g1"],
        datetime(2026, 1, 1, tzinfo=UTC),
        ch=c,  # type: ignore[arg-type]
    ),
    "directory people re-read": lambda c: org_identity_store.people_of(
        "acme",
        ["h1"],
        ch=c,  # type: ignore[arg-type]
    ),
    "directory people a turn did not list": lambda c: org_identity_store.unlisted_people(
        "acme",
        datetime(2026, 1, 1, tzinfo=UTC),
        after="",
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "directory groups re-read": lambda c: org_identity_store.groups_of(
        "acme",
        ["g1"],
        ch=c,  # type: ignore[arg-type]
    ),
    "directory groups a turn did not list": lambda c: org_identity_store.unlisted_groups(
        "acme",
        datetime(2026, 1, 1, tzinfo=UTC),
        after="",
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "org memberships naming an erased user": lambda c: org_identity_store.naming_keys(
        "acme",
        ["ada@example.com"],
        after=("", ""),
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "org memberships naming an erased user, read whole": lambda c: (
        org_identity_store.members_naming(
            "acme",
            ["ada@example.com"],
            [("org-identity", "g1")],
            ch=c,  # type: ignore[arg-type]
        )
    ),
    # A placement decides on its target read again under the decision's lease, and a new
    # proposal supersedes the pending ones this reads.
    "decision placement target": _placement_target,
    "pending proposals a placement supersedes": lambda c: decision_lineage_write._pending(
        "acme", _DECISION
    ),
    # A placement folds the edges this reads, and a retire counts them as other sources.
    "decision edges a placement or a retire decides on": lambda c: decision_current.key_edges(
        "acme", _DECISION, None
    ),
    # A retire tombstones the versions this reads.
    "decision versions a retire tombstones": lambda c: decision_current.held_versions(
        "acme", "team", _DECISION[4]
    ),
    "vectors of a decision left stating nothing": _emptied_decision_vectors,
    # A namespace erasure's receipt counts the transcriptions it cuts by this read.
    "open transcriptions of an erased namespace": lambda c: ingestions.open_in_lane(
        "acme",
        ["team", "acl-" + "0" * 24],
        lane=Lane.TRANSCRIBE,
        ch=c,  # type: ignore[arg-type]
    ),
    # The governance journal's drainer drops an outbox day once these ids are all held and
    # the rows it read of the absent ones journalled, and reads a straggler window's ids
    # only when its count differs.
    "outbox day ids before the day is dropped": lambda c: governance_outbox.day_ids(
        date(2026, 3, 1),
        governance_outbox.FIRST_ID,
        10,
        in_pg=False,
        ch=c,  # type: ignore[arg-type]
    ),
    "outbox rows of the absent ids before the day is dropped": lambda c: (
        governance_outbox.rows_by_id(
            datetime(2026, 3, 1),
            datetime(2026, 3, 2),
            [governance_outbox.FIRST_ID],
            in_pg=False,
            ch=c,  # type: ignore[arg-type]
        )
    ),
    "outbox straggler window count": lambda c: governance_outbox.window_count(
        datetime(2026, 3, 1),
        datetime(2026, 3, 2),
        in_pg=False,
        ch=c,  # type: ignore[arg-type]
    ),
    "outbox straggler window ids": lambda c: governance_outbox.window_ids(
        datetime(2026, 3, 1),
        datetime(2026, 3, 2),
        (datetime(2026, 3, 1), governance_outbox.FIRST_ID),
        10,
        in_pg=False,
        ch=c,  # type: ignore[arg-type]
    ),
    # A run's record labels its writes: its begin row, its levels and its markers.
    "run record": lambda c: run_reads.reads_of("acme", "run:r1"),
    # The heads of the memories and documents a write cites decide its label.
    "label heads of cited memories": lambda c: label_heads_by_keys(
        Identity(org="acme", namespace="team", agent="*", user_id="*", session_id="*"),
        ["k1", "k2"],
        scope=WHOLE_NAMESPACE,
        ch=c,  # type: ignore[arg-type]
    ),
    # The label sets the cited memories' heads carry pick the sets a write's label checks.
    "label columns of cited memories": lambda c: label_rows_by_keys(
        "acme",
        "team~derived",
        ["k1", "k2"],
        scope=WHOLE_NAMESPACE,
        ch=c,  # type: ignore[arg-type]
    ),
    # Which active records a record read leaves out by their writer's memory row.
    "writers of the records a record read judges": _record_writers,
    # The record history's start leaves out those records by the same rows.
    "record history start under a removal": _record_history_start,
    # The record conflicts leave out the rows that quote those records.
    "record conflicts under a removal": _record_conflicts,
    "writers of the records a page of record conflicts quotes": _record_conflicts_quoted_writers,
    # A record query's page leaves out those records before its LIMIT.
    "record query under a removal": _record_query,
    # memory.record.query and memory.record.conflicts leave out the record of a `high`
    # memory, under any label scope.
    "record reads under a scope that leaves out no row": _record_reads_under_a_plain_scope,
    "record history versions": _record_history_versions,
    "record query audience cost": _record_audience_cost,
    # The records leg of a search judges each record by its writer's memory row.
    "search records leg": _search_records_leg,
    # A record write judges the key's active record by its writer's versions.
    "high versions of a record's writer": lambda c: high_identity_keys(
        "acme",
        "team",
        [("a", "-", "-", "k1")],
        ch=c,  # type: ignore[arg-type]
    ),
    # The heads a write revises pick the version it keeps the label of.
    "label heads of revised keys": lambda c: label_heads_by_identity_keys(
        [("acme", "team", "a", "-", "-", "k1")],
        ch=c,  # type: ignore[arg-type]
    ),
    # The rows an evidence export's links and chunks name decide which it leaves out, and
    # the digests of the sessions a served link names which links are left out.
    "hidden keys of exported evidence": lambda c: hidden_keys(
        "acme",
        "team",
        ["k1", "k2"],
        ch=c,  # type: ignore[arg-type]
    ),
    "withheld parents of exported chunks": lambda c: withheld_writer_keys(
        "acme",
        "team",
        [WriterKey("a", "-", "k1")],
        ch=c,  # type: ignore[arg-type]
    ),
    # The chunks a search trace row's ids name decide which of those ids it lists.
    "chunks a trace row lists": lambda c: read_chunks(
        "acme",
        "team",
        [("s1", 0)],
        ch=c,  # type: ignore[arg-type]
    ),
    # The summaries of the entities a search hit names decide which of those hits' keys a
    # read of the searches served lists.
    "entity summaries a trace row lists": lambda c: read_entity_summaries(
        "acme",
        "team",
        ["alice"],
        ch=c,  # type: ignore[arg-type]
    ),
    # The rows a search trace row names its hits by decide which of those hits it lists.
    "rows a trace row names": lambda c: rows_read(
        "acme",
        "team",
        [("team", "00000000-0000-0000-0000-000000000001", "k1")],
        ch=c,  # type: ignore[arg-type]
    ),
    # A shadow row of a set no longer stored decides whether a trace's hits that name no
    # row are listed.
    "shadow rows of other label sets": lambda c: shadow_holds_other_sets(
        "acme",
        "team~derived",
        [7],
        ["loom.memory"],
        ch=c,  # type: ignore[arg-type]
    ),
    # A shadow's memory row of a set no longer stored decides whether a coding session's
    # receipts there are judged.
    "shadows' memory rows of other label sets": lambda c: memory_shadows_holding_other_sets(
        "acme",
        {"team~derived": frozenset({7}), "ops~derived": frozenset()},
        ch=c,  # type: ignore[arg-type]
    ),
    # A live shared copy at a key no memory row holds decides whether a trace's hit that
    # names no row is served.
    "live shared keys a name judgment reads": lambda c: shared_repo.live_keys(
        "acme",
        "team",
        ["k1", "k2"],
        ch=c,  # type: ignore[arg-type]
    ),
    "session digests named by served links": lambda c: _through(
        link_ends,
        link_ends.withheld_digests("acme", "team", ["summary:s1"], scope=WHOLE_NAMESPACE),
        c,
    ),
    # The live rows in a narrowed read scope pick the links memory.provenance serves it.
    "link ends in a narrowed read scope": lambda c: keys_held_in_scope(
        "acme",
        "team",
        ["k1", "k2"],
        scope=ReadFilters(scope="own_user", user_id="u1", session_id=None),
        ch=c,  # type: ignore[arg-type]
    ),
    "label heads of cited documents": lambda c: documents.head_reach(
        "acme",
        "team",
        ["a.md", "b.md"],
        ch=c,  # type: ignore[arg-type]
    ),
    # The heads `knowledge.get` serves decide a citation check's and a proposal source's
    # answer, and each name's live head whether a row every reader reads may cite it.
    "served heads of cited documents": lambda c: documents.head_reach(
        "acme",
        "team",
        ["a.md", "b.md"],
        sized=True,
        ch=c,  # type: ignore[arg-type]
    ),
    "share heads of cited documents": lambda c: documents.share_heads(
        "acme",
        "team",
        ["a.md", "b.md"],
        ch=c,  # type: ignore[arg-type]
    ),
    # The label a shadow document's mark episodes carry decides who reads them.
    "label heads of shadow documents' episodes": lambda c: documents.mark_label_heads(
        "acme",
        "team~derived",
        ["a.md", "b.md"],
        ch=c,  # type: ignore[arg-type]
    ),
    "stored labels of shadow documents' episodes": _stored_episode_labels,
    "stored parses of shadow documents a wave writes no parse of": _shadow_parse_stamps,
    "labels of the versions shadow documents' parses were taken from": _shadow_version_labels,
    # A search's facet counts admit a mirror's copies by the list each group carries, and
    # count them by the admission term that picks the copies of the admitted lists.
    "facet counts' access-list groups": _facet_mirror_lists,
    "facet counts over admitted mirrored copies": lambda c: document_facets.counts(
        ["org = {org:String}", "namespace IN {nss:Array(String)}", document_facets.admission_sql()],
        {"org": "acme", "nss": ["docs", "acl-mirror"]},
        fields=["component"],
        values=10,
        mirrors=True,
        ch=c,  # type: ignore[arg-type]
    ),
    # A facets dataset aggregates and measures the fields of the same count set.
    "facets dataset presence over admitted mirrored copies": lambda c: document_facets.presence(
        ["org = {org:String}", "namespace IN {nss:Array(String)}", document_facets.admission_sql()],
        {"org": "acme", "nss": ["docs", "acl-mirror"]},
        columns=[("component", "keyword")],
        mirrors=True,
        ch=c,  # type: ignore[arg-type]
    ),
    "facets dataset aggregate over admitted mirrored copies": lambda c: facet_query_store.run(
        "SELECT count() FROM loom.chunks WHERE org = {org:String}",
        {"org": "acme"},
        mirrors=True,
        ch=c,  # type: ignore[arg-type]
    ),
    # A shadow's label sets decide which of its rows a read admits.
    "label sets of a shadow": lambda c: _label_sets_read(),
    # A labelled write stores its label set unless the shadow holds it live.
    "label set of a labelled write": lambda c: label_sets.stored_set("acme", "c~derived", 1),
    # A labelled write stores a removal entry again unless the summary holds it live.
    "removal entries of a labelled write": lambda c: label_sets.removal_entries(
        "acme", "c", [("e1", 0, "everyone")]
    ),
    # The copies earlier person erasures left that a confirmation erases, and which of
    # them it marks judged.
    "outside rows a confirmation erases": lambda c: outside_rows.for_person(
        "acme",
        ["ops"],
        ["a" * 64],
        kinds=["decision"],
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "outside rows a confirmation marks": lambda c: outside_rows.mark_removed(
        "acme",
        [("ops", '["ops","extractor","-","-","k1"]', "9b0e4c1d-2a3f-4b5c-8d6e-7f8091a2b3c4")],
        "1c2d3e4f-5a6b-4c7d-8e9f-0a1b2c3d4e5f",
        ch=c,  # type: ignore[arg-type]
    ),
    # The erasures that left a namespace's copies unjudged, which refuse its export.
    "outside rows an export refuses on": lambda c: outside_rows.left_in(
        "acme",
        "ops",
        limit=5,
        ch=c,  # type: ignore[arg-type]
    ),
    "rollback check": _rollback_check,
    "tracker feed retirement": _feed_retirement,
    # A source's card says whether an entry that declares nothing is refused or labelled.
    "source card derived flag": lambda c: catalog.card_derived("acme", "docs", "notes", "s1", ch=c),  # type: ignore[arg-type]
    # A label's items, which decide whether a row whose label carries them is served, the
    # sets whose items a read of its own rows checks, the namespace each item's reach is
    # checked on, and the sets that hold an item that left.
    "label item sets": lambda c: namespace_labels.item_sets("acme", [7]),
    # The label sets of a key's heads a capped shadow's load did not reach: whether a head
    # is a person's kept version, which no write removes in passing.
    "label sets by id": lambda c: namespace_labels.sets_by_id("acme", "c~derived", [7]),
    "live label sets by id": lambda c: namespace_labels.live_sets_by_id("acme", "c~derived", [7]),
    "label sets holding own rows": _label_sets_holding_own_rows,
    # The org's open publication requests by holder, which count a holder's requests, and
    # those naming one holder, whose versions its reads admit.
    "open publication requests by holder": lambda c: namespace_labels._load_open_requests("acme"),
    "publication requests naming a holder": _requests_naming,
    # A row's requests and one request by id, which decide whether a request is opened,
    # declined, published or withdrawn.
    "publication requests of a row": lambda c: publication_requests.of_row(
        "acme", "6f1c2a52-9d4e-4b8a-9c5e-1f2a3b4c5d6e"
    ),
    "publication request by id": lambda c: publication_requests.by_id("acme", "r1"),
    # The label sets that hold a person's kept entry, which the kept count counts under.
    "label sets holding a kept entry": lambda c: namespace_labels.kept_sets("acme", "ana"),
    "item check mirror owners": lambda c: item_check.check("acme", [_LABEL_ITEM]),
    # Whether a disclosure's caller may publish an item: its collection, document and
    # source's option, read again at the preview and the confirm.
    "disclosure rights": _disclosure_rights,
    # Whether a row that reads for nobody is there and its caller may delete it: its head,
    # its label set and whether an item of its label left Loom.
    "unreadable row delete": _unreadable_delete,
    "label item sets holding an item": lambda c: label_item_sets.sets_holding(
        "acme", [_LABEL_ITEM]
    ),
    # From those sets to the label sets that carry them and the rows those label: what a
    # person erasure finds as built from its items behind a mirror line.
    "label sets carrying an item set": lambda c: label_sets.carrying("acme", [7]),
    # The item set a cited or revised row's label set carries, read by its key when the
    # loaded sets lack it: what a write settles over.
    "labels.items_carried": lambda c: label_sets.items_carried("acme", [("docs~derived", 7)]),
    "per-item reader check": _reader_check,
    "rows whose label carries an item set": lambda c: derived_rows.labelled_keys(
        "acme",
        [("docs~derived", 7)],
        ch=c,  # type: ignore[arg-type]
    ),
    # Whether a document linked into a mirror a search read up to its bound is hidden.
    "links into a mirror a search cut": lambda c: derived_rows.links_into(
        "acme",
        [("docs", "wiki://acme/notes")],
        ["acl-0123456789abcdef01234567"],
        ch=c,  # type: ignore[arg-type]
    ),
    # Whether a purge retired a set, which decides the id a write stores its items under.
    "label item set retired": lambda c: label_item_sets.retired("acme", 7),
    # The sets a whole purge of a document retires, which no reader reads again.
    "purge retires item sets": lambda c: document_purge._retire_item_sets(
        document_purge._ITEM_SCOPE,
        {"org": "acme", "ns": "docs", "full": ["doc://a"]},
        c,  # type: ignore[arg-type]
    ),
    # The newest derivation record at a change's closing owner, which decides whether a
    # whole purge of a document there deletes the change's record too.
    "purge closing records": lambda c: document_purge._closing_records(
        "acme",
        "docs",
        ["code:closing/github://o/n/pull/5"],
        c,  # type: ignore[arg-type]
    ),
    # The shadow's label sets that carry no items: an export leaves every other row behind.
    "export plain label sets": lambda c: instance_export._plain_label_sets(
        c, "acme", "docs~derived"
    ),
    # Who may label an assistant answer's run is decided on its answer row.
    "answer run lookup": lambda c: feedback_store.answer_by_run(
        "acme", "assistant-" + "0" * 32, retention=365
    ),
    # A draw of a decision sample is refused while the namespace's task is open.
    "decision sample open task": lambda c: decision_strata_store.latest_task("acme", "policies"),
    # A get or close of a named task answers 404 for a task of another namespace, and a
    # close writes only over an open one.
    "decision sample named task": lambda c: decision_strata_store.task("acme", "policies", "t1"),
    # A labeller acts only on a set they hold a claim on, and a claim seats a labeller by
    # the claims read after its own.
    "decision label sets": lambda c: decision_strata_store.set_rows(
        "acme", "policies", "t1", ["s1"]
    ),
    "decision label item": lambda c: decision_strata_store.item_set_rows(
        "acme", "policies", "t1", "i1"
    ),
    "decision label held": lambda c: decision_strata_store.held_by(
        "acme", "policies", "t1", "ana@example.com", "labelling", after="", limit=21
    ),
    "decision label scan": lambda c: decision_strata_store.claim_scan(
        "acme", "policies", "t1", kind="labelling", labeller="ana@example.com", seed=7
    ),
    # Whether a close settles an answer report is decided on the label it reads.
    "answer label lookup": lambda c: feedback_store.label_of(
        "acme", "assistant-" + "0" * 32, "ada@example.com", retention=365
    ),
    # A grant of a collection to the public confirms only its caller's own dry run, and
    # never a collection whose directory row says restricted.
    "public grant confirm's dry run record": lambda c: public_previews.recorded(
        "acme",
        "col-launch",
        "a" * 64,
        "human:ana",
        ch=c,  # type: ignore[arg-type]
    ),
    "public grant classification": lambda c: public_grant.stored_restricted("acme", "col-launch"),
    # The confirm's hash: the collection's grants, label settings and lapsing removals.
    "public grant hash": lambda c: public_grant.stored_hash("acme", "col-launch"),
    # The person stores a mail source's personal-mailbox guard reads, and the card whose
    # mailboxes each claim decides.
    "mail guard provisioning addresses": _scim_addresses,
    "mail guard account addresses": lambda c: alias_rows.held_by_accounts(
        "acme", ["ada@example.com"]
    ),
    "mail guard released account addresses": lambda c: alias_rows.released_by_accounts(
        "acme", ["ada@example.com"]
    ),
    "mail guard alias addresses": lambda c: alias_rows.addresses_named("acme", ["ada@example.com"]),
    "mail guard address history": lambda c: person_addresses.held([("acme", "a" * 64)]),
    "mail guard keep-out hashes": lambda c: speaker_suppressions.email_hashes_held(
        "acme",
        ["a" * 64],
        ch=c,  # type: ignore[arg-type]
    ),
    "source card mail fields": lambda c: catalog.read_mail("acme", "docs", [("notes", "s1")], ch=c),  # type: ignore[arg-type]
    # The stamp pass's read of what a worker source's card says it needs.
    "source card acknowledgement fields": lambda c: catalog.read_ack_fields(
        "acme",
        "docs",
        [("notes", "s1")],
        ch=c,  # type: ignore[arg-type]
    ),
    # The list a mail source's upload is stored with: its mailbox's newest thread's.
    "newest thread list of a mailbox": lambda c: source_store.mailbox_access(
        "acme",
        "docs",
        "s1",
        "help@example.com",
        ch=c,  # type: ignore[arg-type]
    ),
    # The copies mail uploads wrote for a mailbox whose list a turn's end renews, those off
    # its entries first, then the oldest, read after the turn's own writes.
    "uploaded threads of a mailbox, those off its entries first, then the oldest": _sequential(
        lambda c: source_store.uploaded_threads(
            "acme",
            "docs",
            "s1",
            "a" * 64,
            "{}",
            0,
            500,
            ch=c,  # type: ignore[arg-type]
        )
    ),
    # A worker-fed source's terms in force, which decide its rolling window: a purge, a
    # release, a refused pin, a draw and whether a put derives its copy again. Read at
    # sequential consistency, so a card or a declared contract written moments ago bounds it.
    "worker-fed source's card terms": _sequential(lambda c: source_windows.card_of(_ASSIGNED)),
    "worker-fed sources' cards": _sequential(
        lambda c: source_windows.fed_windows("acme", [(_ASSIGNED, {})])
    ),
    "sources' windows": _sequential(lambda c: source_windows.windows([_ASSIGNED])),
    # The active source a copy's address or name names, whose window decides the copy: a
    # removal's blanked card is never missed on a lagging replica.
    "copies' writers": _sequential(
        lambda c: source_windows.resolve_rolling(
            "acme",
            {
                "copy": ("docs", assigned_uri("00000000-0000-4000-8000-000000000001", "c1"), {}),
                "drive": ("docs", "gdrive://f1", {"source_kind": "gdrive", "source_name": "notes"}),
            },
        )
    ),
    # The governance pass's active sources, read once for its legs: a source it misses is
    # neither governed nor swept in the pass, and the rolling leg does not count it overdue.
    "governance pass's active sources": _sequential(lambda c: PassReads().active_sources()),
    # The rolling leg's reads of a source's sync state, which decide its window, whether it
    # is swept and what the sweep removes and stamps: the pass's read of them all, and each
    # sweep's read again under its leases, at sequential consistency.
    "rolling pass's sync states": _rolling_pass_states,
    "rolling sweep's sync state": _sequential(lambda c: rolling_sweep._read_state(_ASSIGNED)),
    # The rolling leg's other reads that decide what it sweeps and stamps: the removed
    # sources, the mirrors its sources' copies live in, the older builds' heartbeats, and
    # the edges it stamps.
    "rolling leg's removed sources": lambda c: source_store.removed_sources(
        rolling_sweep.ROLLING_KINDS,
        ch=c,  # type: ignore[arg-type]
    ),
    "rolling pass's mirrors": _rolling_homes,
    "rolling leg's heartbeats": _rolling_heartbeats,
    "rolling stamp's edges": _rolling_stamp,
    # The sweep's reads that pick the copies it removes: the heads and removals of retired
    # addresses, the heads its version purge reads its floors from, and the addresses a
    # hold deferred, which it leaves to the hold's release.
    "rolling sweep's retired heads": _rolling_retired_heads,
    "rolling sweep's retired removals": _rolling_retired_removals,
    "rolling sweep's version heads": _rolling_version_heads,
    "rolling sweep's deferred copies": lambda c: rolling_sweep._deferred(_ASSIGNED, "docs"),
    # A declassification's confirm widens exactly the rows its selection reads, and a
    # reviewed confirm settles the writes these read.
    "declassify selection": lambda c: declassify_store.select(
        "acme",
        "team",
        declassify_store.Selector(run="r1"),
        entries=["legal#0"],
        removals=["legal#0:public"],
        cap=11,
    ),
    "reviewed declared writes": lambda c: declassify.reviewed_writes("acme", "team", "r1", cap=10),
    # The labelled task lines a count leaves out for a reader whose check refuses them.
    "labelled task lines of a count": lambda c: task_repo.labelled_counts(
        "acme",
        inbox="ops",
        ch=c,  # type: ignore[arg-type]
    ),
    # The labelled task lines a cursor page drops every event of for a refused reader.
    "labelled task lines of a cursor page": lambda c: task_repo.task_line_sets(
        "acme",
        [("ops", "00000000-0000-4000-8000-000000000001")],
        ch=c,  # type: ignore[arg-type]
    ),
    "connected source cover": _source_cover,
    # The heads a past-time list counts for keys left out for a hidden deciding version.
    "past-time list's hidden heads": _past_time_hidden_heads,
    # The read of a failed text write's row at its version, which decides whether its
    # chunks are dropped: on one server, and on every replica of a replicated cluster.
    "text write settle": lambda c: _text_write_settle(c, None),
    "text write settle on every replica": lambda c: _text_write_settle(
        c, unconfirmed.Listing("loom", False, {})
    ),
    # The marked and held rows a viewer's compute read leaves out.
    "viewer's compute read": _viewer_compute,
    # An org-wide viewer summary's probes of the namespaces and the re-derivation sources
    # its rows of work on a source's items name, and its registry statement, before it
    # leaves out a per-item source's rows.
    "viewer's item-work probes": _viewer_item_work_probes,
    # A one-namespace summary's registry reads, which decide the same.
    "viewer's registry reads": _viewer_registry_reads,
    # Which of the tombstones a refused rollback batch wrote are still stored, before it
    # writes those links live again.
    "rollback turn link restoration": lambda c: apart_turns.restore_turn_links(
        "acme",
        "team~derived",
        [
            {
                "memory_key": "k",
                "memory_id": "00000000-0000-4000-8000-00000000000a",
                "evidence_id": "00000000-0000-4000-8000-00000000000b",
                "created_at": datetime(2026, 1, 1, 0, 0, 1),
                "tombstoned_at": datetime(2026, 1, 1),
            }
        ],
        ch=c,  # type: ignore[arg-type]
    ),
}


# The funnels whose store the unit suite stands in for in every other test
# (`tests/unit/conftest.py`), by the marker that keeps the real one.
_STOOD_IN: dict[str, pytest.MarkDecorator | tuple[pytest.MarkDecorator, ...]] = {
    "decision sample admitted documents": (pytest.mark.copy_stamps, pytest.mark.withhold_cards),
    "withheld sources": pytest.mark.ack_due,
    "mail guard address history": pytest.mark.address_history,
    "source card mail fields": pytest.mark.source_controls,
    "source card acknowledgement fields": pytest.mark.source_controls,
    "disclosure rights": pytest.mark.source_controls,
    "worker-fed source's card terms": pytest.mark.source_controls,
    "worker-fed sources' cards": pytest.mark.source_controls,
    "sources' windows": pytest.mark.source_controls,
    "rolling sweep's deferred copies": pytest.mark.legal_holds,
    "stored rows' erasure hold": pytest.mark.erasure_hold,
    "working memory's erasure hold": pytest.mark.erasure_hold,
}


@pytest.mark.registry_rows  # the registry's own reads are the statements
@pytest.mark.parametrize("self_service", [True, False])
async def test_the_registry_reads_of_a_repository_namespace_are_decision_reads(
    monkeypatch: pytest.MonkeyPatch, self_service: bool
) -> None:
    """Whether a namespace is a repository's admits or refuses platform or org admin
    authority on it and decides whether a retired repository's ref rows are deleted: the
    point read and the read of an org's namespaces are current and send the condition
    cache off, with self-service on and for the gate's read with it off."""
    client = _SettingsRecorder()
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr("server.settings.settings.code_self_service_enabled", self_service)
    off_too = not self_service
    assert not await repo_registry.registered("acme", "code-gone", self_service_off_too=off_too)
    assert not await repo_registry.registered_namespaces("acme", self_service_off_too=off_too)
    assert len(client.sent) == 2
    for _sql, sent in client.sent:
        assert (sent["use_query_condition_cache"], sent["select_sequential_consistency"]) == (0, 1)
    assert not ch.decision_reads_var.get()


# An operator entry: with no registry row, `live_row` answers None for it.
_ENTRY = SimpleNamespace(org="acme", namespace="code-app", source="config")


async def _registry_snapshot(client: _SettingsRecorder) -> None:
    """The read of the registry's rows into the snapshot a process serves."""
    with pytest.MonkeyPatch.context() as patch:
        # Set to itself, so the context restores the stamp the read writes.
        patch.setattr(repo_registry, "_LOADED_AT", repo_registry._LOADED_AT)
        assert await repo_registry.read_registry(client)


async def _tracker_active_store(client: _SettingsRecorder) -> None:
    """The keyed read of the store a tracker binding reads, past this process's copy."""
    tracker_registry.forget_active("acme", "issues")
    try:
        await tracker_registry.active_store("acme", "issues")
    finally:
        tracker_registry.forget_active("acme", "issues")


async def _page_entry_retirement(client: _SettingsRecorder) -> None:
    """A page entry's retirement: the count of its live row, then the insert that selects
    the row again and writes it inactive."""
    record = client.query_one

    async def live(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> dict[str, Any]:
        await record(sql, params, settings, **kw)
        return {"n": 1}

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_one", live)
        assert await retire.deactivate_registry_row(client, "acme", "code-app")
    assert [sql.split()[0] for sql, _ in client.sent] == ["SELECT", "INSERT"]


async def _branch_entry_directory_row(client: _SettingsRecorder) -> None:
    """The directory row of the entry a branch is added from, read for the access the
    branch takes; the classification snapshot answers with no statement, and the entry's
    registry row is the caller's to read (none here)."""

    async def unrestricted(org: str, namespace: str) -> bool:
        return False

    entry = repo_registry.row_to_config({"org": "acme", "namespace": "code-app", "repo": "o/x"})
    asked = CodeRepoAddBranchInput(
        org="acme", namespace="code-app", branch="dev", inherits_trunk_access=False
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(namespace_classification, "is_restricted", unrestricted)
        await repo_admin._taken_from(asked, entry, None)
    assert "loom.namespaces" in client.sent[-1][0]


async def _repository_directory_row(client: _SettingsRecorder) -> None:
    """The directory row the repository handlers decide by."""
    await repo_admin._directory_row(client, "acme", "code-app")
    assert "loom.namespaces" in client.sent[-1][0]


# The registry's other reads that decide, each driven against the recording client, and
# whether the function reads at sequential consistency itself.
REGISTRY_READS: dict[str, tuple[Callable[[_SettingsRecorder], Awaitable[Any]], bool]] = {
    # The repository cap admits or refuses an add on it.
    "repository count": (lambda c: repo_registry.active_count("acme", c), False),
    # `code.repo.set_access` refuses a removed branch on it, or writes its next version;
    # `code.repo.add_branch` refuses on it, or seals the branch's row from its token.
    "row an access change replaces and a branch add opens": (
        lambda c: repo_registry.live_row(_ENTRY, c),
        True,
    ),
    # A registration takes a name back restricted by it, `code.repo.set_access` holds a
    # write to it and finds a branch's access in it, and a retirement is refused by it.
    # Each caller that decides access reads it in order, under its claims or its own
    # `sequential_reads()`.
    "directory row the repository handlers decide by": (_repository_directory_row, False),
    # `code.repo.add_branch` registers the branch restricted or closed by it, and reads
    # it in order itself: its first read holds no claim.
    "directory row a branch takes its entry's access from": (
        _branch_entry_directory_row,
        True,
    ),
    # The registrar registers, opens, narrows or widens the namespace's directory row by
    # it, under claims that make the read current
    # (`tests/unit/test_registry_narrow_only.py`).
    "row a directory write follows": (lambda c: code_registry._access_row(_ENTRY, c), False),
    # The authorization gate reads the snapshot before it asks `registered`, and the
    # vocabulary reconcile pass names the retired repositories from it; a caller that
    # needs it current reads it under its own `sequential_reads()`.
    "snapshot": (_registry_snapshot, False),
    # A short answer leaves a repository listed whose namespace the removal then erases.
    # The removal's account claim makes both statements current.
    "retirement of a page entry": (_page_entry_retirement, False),
    # A host's sweeps remove the mirror, checkouts and caches of an entry it leaves out.
    "active rows a sweep keeps": (lambda c: mirrors._active_entries("mirror sweep"), False),
    # Every tracker request serves from the store this read names, and a retired binding's
    # namespaces serve nothing; it reads in order itself.
    "store a tracker binding reads": (_tracker_active_store, True),
}


@pytest.mark.parametrize("read", sorted(REGISTRY_READS))
async def test_a_registry_read_that_decides_sends_the_cache_off(
    read: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each statement of a registry read that admits, refuses, retires or lists what is
    kept sends the condition cache off, and reads at sequential consistency where the
    function asks for it itself."""
    drive, current = REGISTRY_READS[read]
    client = _SettingsRecorder()
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    await drive(client)
    assert client.sent, "the read sent no statement"
    for sql, sent in client.sent:
        assert sent.get("use_query_condition_cache") == 0, sql
        assert sent.get("select_sequential_consistency") == (1 if current else None), sql
    assert not ch.decision_reads_var.get()


@pytest.mark.claim_cap  # the grant cache reads through its own statement here
@pytest.mark.page_documents  # a copy's row read is a decision statement too
@pytest.mark.review_gate  # exercise the namespace rule read instead of the all-off fixture
@pytest.mark.parametrize(
    "funnel", [pytest.param(f, marks=_STOOD_IN.get(f, ())) for f in sorted(FUNNELS)]
)
async def test_every_statement_of_a_decision_funnel_sends_the_cache_off(
    funnel: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _SettingsRecorder()
    for module in (
        "server.core.ch",
        "server.core.idempotency",
        "server.auth.scim",
        "server.auth.alias_rows",
    ):
        monkeypatch.setattr(f"{module}.get_client", lambda: client)
    await FUNNELS[funnel](client)
    assert client.sent, "the funnel sent no statement"
    on = [sql for sql, sent in client.sent if sent.get("use_query_condition_cache") != 0]
    assert on == [], on
    assert not ch.decision_reads_var.get()


async def test_the_feed_retention_binding_a_run_reads_first_keeps_the_condition_cache() -> None:
    """No statement with a JOIN reads `feed_retention`, so the binding a run reads first is
    a plain read, and a repository that follows no source sends no setting a record server
    older than the condition cache refuses. A repository that follows a source reads the
    server's version, also a plain read, and with a window that starts after the cut-off
    reads which of its streams hold rows as a decision, before any request."""
    client = _SettingsRecorder()
    binding: dict[str, Any] = {}

    async def query_one(sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        await client.query_all(sql, params)  # recorded
        if "AS version" in sql:
            return {"version": "25.3.1.1"}
        return (binding or None) if "FROM feed_retention" in sql else None

    async def retention() -> tracker_feed.FeedRetention | None:
        return await tracker_feed._retention(client, "acme", "acme/widgets", 8, deletes=True)  # type: ignore[arg-type]

    source = KnowledgeSource(org="acme", namespace="docs", name="notes", kind="mcp", source_id="s1")
    controls = Controls("s1", retention_days=365, backfill_days=30)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_one", query_one)
        assert await retention() is None
        [(sql, sent)] = client.sent
        assert "FROM feed_retention" in sql and "use_query_condition_cache" not in sent
        binding.update(source_namespace="docs", source_name="notes", source_id="s1")
        patch.setattr(tracker_feed.read_item, "source", AsyncMock(return_value=source))
        patch.setattr(tracker_feed.domain, "follows_retention", lambda src, repo: True)
        patch.setattr(
            tracker_feed.source_controls, "controls_for_turn", AsyncMock(return_value=controls)
        )
        patch.setattr(tracker_feed.legal_holds, "held_set", AsyncMock(return_value=EMPTY))
        bound = await retention()
    assert bound is not None and bound.cutoff is not None
    (_, first), (_, version), (sql, sent) = client.sent[1:]
    assert "use_query_condition_cache" not in first and "use_query_condition_cache" not in version
    assert "DISTINCT stream" in sql and sent.get("use_query_condition_cache") == 0


async def test_the_mirror_candidate_stream_keeps_the_condition_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stream reads under `sequential_reads()` and keeps the cache: a short stream loses
    hits but admits none, since every candidate it yields still passes the mirror's
    permission check."""
    client = _SettingsRecorder()
    monkeypatch.setattr(source_search.store, "get_client", lambda: client)
    monkeypatch.setattr(source_search.pg, "enabled", lambda: False)

    async def admits_none(batch: list[Any], *, chunks: bool = False) -> list[Any]:
        return []

    plan = SimpleNamespace(
        discovery_sources={("acl-mirror", "s1"): "docs"},
        discovery_reader=None,
        check=admits_none,
        discovery_keys=lambda: ["anyone"],
        discovery_tags=lambda: [],
        unpresented=lambda: [],
        failed=False,
        unread=False,
    )
    query = HybridSearchQuery("acme", ("docs",), "notes", [1.0], 2, tokens=["notes"])
    assert await source_search.collect_leg(plan, query, "semantic", limit=2) == []  # type: ignore[arg-type]
    assert not plan.failed
    [(_sql, sent)] = client.sent
    assert sent["select_sequential_consistency"] == 1
    assert "use_query_condition_cache" not in sent


# The calls that hand a statement to a ClickHouse client, or fetch one.
_SENDS = frozenset(
    {
        "query_one",
        "query_all",
        "query_all_sliced",
        "query_columns",
        "raw_bytes",
        "raw_stream",
        "execute",
        "insert",
        "_default_client",
        "get_client",
    }
)


def _sent_outside_read(source: str) -> list[tuple[str, int]]:
    """(name, line) of each call of `_SENDS` in `source` outside its function `_read`."""
    tree = ast.parse(source)
    inside: set[int] = set()
    for fn in ast.walk(tree):
        if isinstance(fn, ast.AsyncFunctionDef) and fn.name == "_read":
            inside = {id(node) for node in ast.walk(fn)}
    assert inside, "the module has no _read"
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or id(node) in inside:
            continue
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
        if name in _SENDS:
            found.append((name, node.lineno))
    return found


def test_every_statement_of_the_held_steps_is_sent_by_their_one_read() -> None:
    """`steps_held._read` enters the decision block, and no other call of the module hands
    a statement to a ClickHouse client or fetches one, so every ClickHouse statement of the
    module is a decision statement, one no funnel above reaches included. The scan reads
    the module's own source. It does not see a statement another module's function sends,
    a statement text built here and sent elsewhere, nor a client's method handed on by
    reference and called under another name."""
    assert _sent_outside_read(Path(steps_held.__file__).read_text()) == []


def test_the_scan_of_the_held_steps_names_a_statement_sent_past_the_read() -> None:
    """A listed call outside `_read` is named whether it is written as a client's method
    or as a bare name."""
    source = (
        "async def _read(ch, sql):\n"
        "    return await ch.query_all(sql)\n"
        "\n"
        "async def held(ch, sql):\n"
        "    return await ch.query_all(sql)\n"
        "\n"
        "async def sliced(sql):\n"
        '    return await query_all_sliced(_default_client(), sql, {}, "k")\n'
    )
    assert _sent_outside_read(source) == [
        ("query_all", 5),
        ("query_all_sliced", 8),
        ("_default_client", 8),
    ]


def test_the_scan_of_the_held_steps_names_a_columnar_and_a_raw_read_past_the_read() -> None:
    """The client's columnar read and its raw read hand a statement to ClickHouse too."""
    source = (
        "async def _read(ch, sql):\n"
        "    return await ch.query_all(sql)\n"
        "\n"
        "async def held(ch, sql):\n"
        "    await ch.query_columns(sql)\n"
        "    return await ch.raw_bytes(sql)\n"
    )
    assert sorted(_sent_outside_read(source)) == [("query_columns", 5), ("raw_bytes", 6)]
