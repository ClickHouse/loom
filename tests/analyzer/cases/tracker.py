"""Loom's own tables of the tracker plane.

- The issue–PR link candidates table: the pass's insert is a VALUES insert
  (unchecked); the readers are point reads on the key, the PR direction and
  the stamp reads.
- The per-test daily roll-up's readers: the coverage ledger,
  one test's window, the co-failure hours and the window's median.
- The set-wide backport report's table: one branch's rows,
  every branch's, the pass's stamps and the trunk ledger's labelled fixes.
- The tracker record's own vectors: the pass's digest scan
  and keyed rows, the leg's stored-vector point read, the cosine scan with its
  wall and exclusion, and the namespace stats.
- The tracker registry: the keyed read of the store a binding reads now.

- A tracker binding on Loom's store: an item read by ref over both families with their
  facets, build history by repository, a release read by a facet value, a list read by
  one facet column and a read of the `edges` projection (strong links, `moved` aliases
  and readable ends). Each runs with the plain label condition and with one that admits
  the read namespace's shadow.

The statements of `TrackerSource` over an external database run at that database, not
here; the corpus holds loom's side."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime
from typing import Any

from tests.analyzer.cases._common import NS, ORG
from tests.analyzer.corpus import Case, RecordingCH

LINKS_MODULE = "server.tracker.store.links"
DAILY_MODULE = "server.tracker.store.daily"
GAPS_MODULE = "server.code.store.backport_gaps"
EMBED_MODULE = "server.tracker.store.embed"
REGISTRY_MODULE = "server.tracker.app.registry_sources"


async def _links(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.tracker.store.links import TrackerLinksRepo

    repo = TrackerLinksRepo(ch)  # type: ignore[arg-type]
    await repo.candidates_for_issue(ORG, NS, 118120, limit=c["limit"])
    await repo.candidates_for_pr(ORG, NS, 118497, limit=c["limit"])
    await repo.latest_computed(ORG, NS, [118120, 118121])
    await repo.namespace_stats(ORG, NS)


async def _readers(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.tracker.store.daily import TrackerDailyRepo

    repo = TrackerDailyRepo(ch)  # type: ignore[arg-type]
    d0, d1 = date(2026, 8, 17), date(2026, 9, 16)
    await repo.rolled_days(ORG, NS, d0, d1)
    await repo.window(ORG, NS, "00001_select_1", d0, d1)
    hours = [datetime(2026, 9, 15, 16), datetime(2026, 9, 15, 17)]
    await repo.hour_stats(ORG, NS, hours if c["hours"] else hours[:1])
    await repo.hour_median(ORG, NS, datetime(2026, 8, 17, 4), datetime(2026, 9, 16, 9))
    # The candidate reads for a name no test carries
    for prefix in (True, False):
        await repo.test_names_like(ORG, NS, "02346_text_index", d0, d1, prefix=prefix)


async def _gaps(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.code.store.backport_gaps import CodeBackportGapsRepo
    from server.code.store.index import CodeRepo

    repo = CodeBackportGapsRepo(ch)  # type: ignore[arg-type]
    since = datetime(2026, 6, 18)
    await repo.rows_for_branch(
        ORG, NS, "code-clickhouse-26-6", since=since, wanted_only=c["wanted"], limit=500
    )
    await repo.rows_for_namespace(ORG, NS, since=since, wanted_only=c["wanted"], limit=500)
    await repo.rows_for_namespace(
        ORG, NS, since=since, wanted_only=c["wanted"], limit=500, branches=["code-clickhouse-26-6"]
    )
    await repo.fix_stamps(ORG, NS, branches=["code-clickhouse-26-6"])
    await repo.namespace_stats(ORG, NS, branches=["code-clickhouse-26-6"])
    code = CodeRepo(ch)  # type: ignore[arg-type]
    await code.labelled_fixes_in_window(ORG, NS, since=since)


async def _embed(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.tracker.store.embed import TrackerEmbedRepo

    repo = TrackerEmbedRepo(ch)  # type: ignore[arg-type]
    await repo.stored(ORG, NS)
    await repo.rows_by_key(ORG, NS, "issue", [119601, 116490])
    await repo.stored_digests(ORG, NS, "issue", [119601, 116490])
    await repo.stored_vector(ORG, NS, "issue", 119601)
    await repo.nearest(
        ORG,
        NS,
        vector=[0.1] * 8,
        dim=8,
        limit=50,
        kinds=["issue", "pr"] if c["walled"] else None,
        before=datetime(2026, 9, 16) if c["walled"] else None,
        exclude=("issue", 119601) if c["walled"] else None,
        # The bisect window's PRs only
        numbers=[119601, 116490] if c["walled"] else None,
    )
    await repo.namespace_stats(ORG, NS)


async def _active_store(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.tracker.app import registry_sources

    # past this process's copy, and none left behind
    registry_sources.forget_active(ORG, "issues")
    try:
        await registry_sources.active_store(ORG, "issues")
    finally:
        registry_sources.forget_active(ORG, "issues")


async def _feed_clock(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.core.rmt_carry import measure_send_clock
    from server.tracker.store.github_feed import clock

    await clock(ch)  # type: ignore[arg-type]
    await measure_send_clock(ch)


# The tracker namespace of the binding on Loom's store, and the spec it reads with: the
# code-host defaults, a facet column a list reads by and a derived release table, from
# release facets or from the issues' links to release boards (`LINK_RELEASES`).
LOOM_TRACKER = "qa-n"
BUILD_REPO = "acme/widgets"
LOOM_SPEC = {
    "read_namespaces": [NS],
    "columns": {
        "state": "state",
        "merged_at": "merged_at",
        "base_branch": "base_ref",
        "primary_component": "component",
    },
    "tables": {
        "release_items": {
            "family": "issue",
            "explode": "release",
            "columns": {
                "release_version": "explode",
                "issue_number": "item:number",
                "issue_repo": "item:container",
                "status": "facet:release_status",
                "issue_state": "facet:state|upper",
            },
        }
    },
}
BUILD_SPEC = {
    "read_namespaces": [NS],
    "tables": {
        "version_history": {
            "family": "change",
            "columns": {
                "repo": "item:container",
                "pull_request_number": "item:pr_number",
                "commit_sha": "facet:commit",
                "parent_commits_sha": "facet:parents",
                "check_start_time": "item:created_at",
                "version": "facet:version",
            },
        },
    },
}
LINK_RELEASES = {
    "family": "issue",
    "explode_links": "member_of",
    "targets": {"github://acme/projects/7": "26.1"},
    "columns": {
        "release_version": "target",
        "issue_number": "item:number",
        "issue_repo": "item:container",
        "status": "link:status",
        "issue_state": "facet:state|upper",
        "fix_version": "link:field.F_fix",
    },
}


@contextmanager
def _loom_binding(shadows: bool, raw: dict[str, Any]) -> Iterator[None]:
    """Register the binding with the caller's view of the read namespace.

    The gate has no derived relations or strong link extractors. The label loader
    admits the read namespace's shadow only when `shadows` is set.
    """
    from server.auth import authz
    from server.core import label_scope, naming
    from server.core.label_scope import LabelScope
    from server.identity.app import namespace_classification
    from server.identity.domain import relations
    from server.knowledge.app import link_audits
    from server.knowledge.app.item_links_read import StrongOnly
    from server.settings import settings
    from server.tracker.app import loom_gate, registry_sources
    from server.tracker.app.source import _AppGate
    from server.tracker.domain import sources as tracker_sources
    from server.tracker.domain import store_loom
    from server.tracker.domain.relation_names import RelationNames
    from server.tracker.domain.sources import DbSource
    from server.tracker.store import source as store_source
    from server.tracker.store.source import base

    class Gate(_AppGate):
        async def active_binding(self, cfg: Any) -> Any:
            return cfg  # the keyed read of the binding's store is its own case

        async def relations(self, org: str, namespace: str) -> RelationNames:
            return RelationNames.of(relations.index(()))

    async def row_reach(org: str, namespace: str, role: Any = None) -> bool:
        return True

    async def is_restricted(org: str, namespace: str) -> bool:
        return False

    async def downgrade_for(org: str, namespaces: Any) -> StrongOnly:
        return StrongOnly(frozenset())

    async def load_relations(org: str, namespace: str) -> relations.RelationIndex:
        return relations.index(())

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        held = {naming.shadow_of(t): (3,) for t in targets or ()} if shadows else {}
        return LabelScope(targets=targets, shadows=held)

    def reset(rows: list[DbSource] | None) -> None:
        tracker_sources.reset_for_tests()
        store_loom.reset_for_tests()
        store_source.reset_cache_for_tests()
        registry_sources.reset_for_tests(rows)

    spec = store_loom.filled(store_loom.StoreSpec.model_validate(raw))
    row = DbSource(
        org=ORG,
        name="code",
        host="",
        port=0,
        secure=True,
        database="",
        user="",
        password="",
        namespaces={LOOM_TRACKER: {"repos": [BUILD_REPO], "restricted": False}},
        store="loom",
        store_spec_json=spec.stored,
    )
    kept = (
        base._gate,
        authz.row_reach,
        namespace_classification.is_restricted,
        link_audits.downgrade_for,
        loom_gate.load_relations,
    )
    kept_loader = label_scope._loader
    settings.tracker_self_service_enabled = True
    settings.tracker_live_serve = True
    settings.tracker_sources_json = ""
    settings.tracker_credentials_json = ""
    reset([row])
    base.install_gate(Gate())
    authz.row_reach = row_reach  # type: ignore[assignment]
    namespace_classification.is_restricted = is_restricted  # type: ignore[assignment]
    link_audits.downgrade_for = downgrade_for  # type: ignore[assignment]
    loom_gate.load_relations = load_relations  # type: ignore[assignment]
    label_scope._loader = load
    try:
        yield
    finally:
        (
            base._gate,
            authz.row_reach,
            namespace_classification.is_restricted,
            link_audits.downgrade_for,
            loom_gate.load_relations,
        ) = kept
        label_scope._loader = kept_loader
        reset(None)


async def _loom_store(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.tracker.store.source import TrackerSource

    raw = {**LOOM_SPEC, "tables": {"release_items": LINK_RELEASES}} if c["links"] else LOOM_SPEC
    with _loom_binding(c["shadows"], raw):
        source = TrackerSource(ORG, LOOM_TRACKER)
        await source.items_by_number(ORG, LOOM_TRACKER, [7])
        await source.release_items(ORG, LOOM_TRACKER, "26.1")
        await source.open_issues_by_component(ORG, LOOM_TRACKER, "Formats")
        await source.duplicate_gold(ORG, LOOM_TRACKER, limit=5)


async def _build_history(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.tracker.store.source import TrackerSource

    with _loom_binding(c["shadows"], BUILD_SPEC):
        source = TrackerSource(ORG, LOOM_TRACKER)
        for sha, pr in (("abc1234", 0), ("", 7), ("abc1234", 7)):
            await source.builds_naming(ORG, LOOM_TRACKER, sha, pr, repo=BUILD_REPO)
        await source.builds_after(ORG, LOOM_TRACKER, datetime(2026, 9, 1), repo=BUILD_REPO)


def cases() -> list[Case]:
    return [
        Case("tracker_links", LINKS_MODULE, _links, {"limit": [10]}),
        Case(
            "tracker_loom_store",
            "server.tracker.domain.store_loom",
            _loom_store,
            {"shadows": (False, True), "links": (False, True)},
        ),
        Case(
            "tracker_build_history",
            "server.tracker.store.source.builds",
            _build_history,
            {"shadows": (False, True)},
        ),
        Case("tracker_embed", EMBED_MODULE, _embed, {"walled": (False, True)}),
        Case("code_backport_gaps", GAPS_MODULE, _gaps, {"wanted": (False, True)}),
        Case("tracker_daily_repo.readers", DAILY_MODULE, _readers, {"hours": (False,)}),
        Case("tracker_registry.active_store", REGISTRY_MODULE, _active_store),
        Case(
            "tracker_feed.receiving_clock",
            "server.tracker.store.github_feed",
            _feed_clock,
            rows=lambda sql, params: [{"ms": 1000}],
        ),
    ]
