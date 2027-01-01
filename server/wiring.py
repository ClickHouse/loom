"""The composition root's wiring: each platform seam gets the domain piece
that fills it.

Platform packages never import a domain (tests/unit/test_package_contracts.py);
where one needs a domain's answer it declares a seam and this module hands
the answer in: the namespace directory the auth gate and the ledger read,
the check behind whoami's `private_notes`,
the domain facts the state gauges read, the observer the ClickHouse client
calls after each insert (the memory plane's recent writes and the entity
graph's write marks), the observer the outbound host check calls for each call to
an unlisted host (a metric, a log line and a ledger row), the guard it runs before
each statement in Postgres mode (the security mirrors' barrier and write guard, and the
refusal of a cell table content shards replace), the content directory's placement a
namespace's creation runs in Postgres mode, the
retention stamps it puts on each row of a table under namespace retention, the writer
a Postgres commit's audit row names and a namespace's review rule judges, the test of a
person's own call that exempts it from a namespace's memory protection, what adds to that
protection's refusal the request a person may be sent, the reader of the
required regression suites a memory commit asks, the content tables and writer the
governance journal's guard and governed writes read, the reader of the orgs past their
deletion's Postgres batches the release leg levels the legal hold record with, the
live sources' cards the knowledge catalogue lists, the check a label's per-item
entries are read through, whether a request reads per-item decisions at all and which of
them it is served, which the audit rows of their reads follow, the recorder of the
addresses a provisioning write names, which a mail source's guard reads, and the
invitations a sign-up through a link reads and spends.
Every process entry point calls `wire()` once before it serves: server/main.py
at import, the worker and the CLI before they run, the test suites from their
conftest.
"""

from __future__ import annotations


def wire() -> None:
    from server.auth import namespace_labels, self_signup
    from server.auth.directory import use_directory
    from server.auth.routes import use_private_notes
    from server.code.app.index import tier_health
    from server.code.app.index import tier_lags as tier_lag_rows
    from server.code.domain.index import repos, tier_lags
    from server.core import (
        content_placement,
        governance_journal,
        hosts,
        namespace_creation,
        pg,
        pg_code_repos,
        pg_mirrors,
        pg_registry,
        shard_replaced_tables,
    )
    from server.core.ch import add_insert_observer, add_statement_guard
    from server.core.datetimes import utc_now
    from server.core.retention_stamps import set_row_stamper
    from server.erasure.store import census, org_deletions
    from server.erasure.store.consent import ConsentPolicy, use_policy
    from server.identity.app import invites, retention_stamp, reviewers
    from server.identity.app.directory import IdentityDirectory
    from server.knowledge.app import anchor_lag, hold_release
    from server.knowledge.domain.live_chunks import live_chunk_sql
    from server.memory.app import (
        blacklist_guard,
        change_requests,
        code_link_lag,
        graph_settle,
        graph_write_marks,
        private_notes,
        provenance,
        publish_requests,
        suite_holds,
    )
    from server.memory.domain.memory_types import NON_SEARCHABLE_TYPES
    from server.memory.store import (
        blacklist_policy,
        key_slices,
        pg_publish,
        protection_gate,
        refusals,
        review_gate,
        suite_gate,
    )
    from server.observability import egress
    from server.observability.budget_notifications import use_observer
    from server.observability.state_inputs import StateInputs, use_state_inputs
    from server.settings import settings
    from server.tasks.app.budget_notifications import schedule

    add_insert_observer(graph_write_marks.observe_insert)
    add_insert_observer(graph_settle.observe_insert)
    hosts.add_refusal_observer(egress.observe)
    if pg.enabled():
        add_statement_guard(pg_mirrors.guard)
        # Documents live on content shards: a reader still naming a cell table they
        # replace fails, and every namespace made gets its directory row.
        add_statement_guard(shard_replaced_tables.guard)
        namespace_creation.register(content_placement.place_on_creation)
        pg_registry.register_mirror()
        pg_code_repos.register_mirror()
    set_row_stamper(retention_stamp.stamp_rows)
    _wire_knowledge()
    # A holder of an open publication request reads its row while it still passes the test.
    namespace_labels.install_request_check(publish_requests.still_holds)
    use_directory(IdentityDirectory())
    use_private_notes(private_notes.availability)
    self_signup.use_invites(invites.LinkSignups())
    use_observer(schedule)
    pg_publish.use_writer(provenance.writer_actor)
    governance_journal.install(
        content_tables=census.content_tables(), actor=provenance.writer_actor
    )
    refusals.use_writer(provenance.writer_actor)
    review_gate.use_writer(provenance.writer_actor)
    review_gate.use_admin_check(reviewers.own_admin_call)
    protection_gate.use_own_call(reviewers.own_call)
    protection_gate.use_next(change_requests.explain)
    hold_release.use_past_batches(org_deletions.past_batches)
    suite_gate.use_reader(
        lambda org, namespace, pairs, ch: suite_holds.read_required(org, namespace, pairs, ch=ch)
    )
    blacklist_policy.use_policy(
        blacklist_policy.BlacklistPolicy(
            capture=lambda org: blacklist_guard.capture_policy(org),
            enforce=lambda *args, **kwargs: blacklist_guard.enforce_rows(*args, **kwargs),
            matches=lambda **kwargs: blacklist_guard.find_match(**kwargs),
        )
    )
    use_policy(
        ConsentPolicy(
            fence=lambda org, kind, value: refusals.erasure_fence(org, kind, value),
            lease_client=lambda ch: refusals._lease_client(ch),
            lock_erasure=lambda *args, **kwargs: refusals.lock_erasure(*args, **kwargs),
            lock_namespaces=lambda *args, **kwargs: refusals.lock_namespaces(*args, **kwargs),
            record_clickhouse=lambda *args, **kwargs: refusals.record_clickhouse(*args, **kwargs),
            record_postgres=lambda *args, **kwargs: refusals.record_postgres(*args, **kwargs),
            insert_clickhouse=lambda *args, **kwargs: refusals.insert_clickhouse(*args, **kwargs),
            insert_postgres=lambda *args, **kwargs: refusals.insert_postgres(*args, **kwargs),
        )
    )
    use_state_inputs(
        StateInputs(
            live_chunk_sql=lambda names: live_chunk_sql(namespace_set=names),
            unembedded_memory_types=tuple(sorted(NON_SEARCHABLE_TYPES)),
            memory_key_slices=key_slices,
            # read through the module at every probe: the registry snapshot moves. An
            # entry another Loom instance indexes runs no tier here and is left out
            code_repos=lambda: repos.local_repos(),
            repos_config_errors=lambda: repos.config_error_count(),
            code_lag_state_keys=tier_lags.LAG_STATE_KEYS,
            code_tier_lag_counts=lambda states: tier_lags.lag_counts(
                states,
                tiers=tier_lag_rows.lag_tiers(),
                now=utc_now(),
                max_age_s=tier_lag_rows.max_age_s(),
                stale_after=settings.code_stale_after_commits,
            ),
            code_tier_counts=lambda: tier_health.fleet_counts(),
            code_link_counts=lambda: (code_link_lag.behind(), code_link_lag.followed()),
            doc_anchor_counts=lambda: (
                anchor_lag.behind(),
                anchor_lag.failing(),
                anchor_lag.mark_lag_p95(),
            ),
        )
    )


def _wire_knowledge() -> None:
    """The catalogue's live and composite cards, the check a label's per-item entries are
    read through, whether a request reads per-item decisions at all and which of them it is
    served, which the audit rows of their reads follow, and the provisioning store's
    recorder of the addresses it drops, which a mail source's guard reads."""
    from server.auth import scim
    from server.core import audit_label, label_scope
    from server.knowledge.app import catalog, item_check, source_access
    from server.knowledge.app.composites import CompositeCards
    from server.knowledge.store import person_addresses
    from server.live.app.cards import LiveCards
    from server.memory.app import decision_mirror

    catalog.register_provider(LiveCards())
    catalog.register_provider(CompositeCards())
    label_scope.install_item_check(item_check.check)
    audit_label.install_copies_check(source_access.serves_copies)
    audit_label.install_decision_items(decision_mirror.admitted_item_hmacs)
    scim.use_address_recorder(
        lambda org, found: person_addresses.record(org, found, person_addresses.PROVISIONING)
    )
