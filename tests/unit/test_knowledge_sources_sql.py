"""The registry reads of document sources, run on clickhouse-local against the real
`loom.knowledge_sources`."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.knowledge.store import sources as store
from tests.unit.clickhouse_local import CLICKHOUSE, FieldBoundCH, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _row(namespace: str, name: str, active: bool, version: int, updated: str = "now()") -> str:
    return (
        "INSERT INTO loom.knowledge_sources (org, namespace, name, source_id, kind, active,"
        f" updated_at, version) VALUES ('o', '{namespace}', '{name}', generateUUIDv4(),"
        f" 'gdrive', {str(active).lower()}, {updated}, {version})"
    )


@pytest.mark.asyncio
async def test_every_source_of_the_namespaces_is_named_active_or_not() -> None:
    ch = LocalCH(
        ddl("knowledge_sources"),
        _row("team-a", "decks", True, 1),
        # Removed: its newest version is inactive.
        _row("team-b", "decks", True, 1),
        _row("team-b", "decks", False, 2),
        _row("team-c", "notes", True, 1),
    )
    names = ["team-a", "team-b", "team-d"]
    assert await store.sources_in("o", names, ch=ch) == [
        ("team-a", "decks"),
        ("team-b", "decks"),
    ]
    assert await store.sources_in("other", names, ch=ch) == []
    assert await store.sources_in("o", [], ch=ch) == []


@pytest.mark.asyncio
async def test_the_sources_retired_since_a_time_are_read() -> None:
    ch = LocalCH(
        ddl("knowledge_sources"),
        _row("team-a", "decks", True, 1),
        _row("team-a", "decks", False, 2),
        _row("team-b", "wiki", True, 1, "now() - INTERVAL 1 HOUR"),
        _row("team-b", "wiki", False, 2, "now() - INTERVAL 1 HOUR"),
        # Added again under the name since: its newest version is active.
        _row("team-a", "notes", True, 1),
        _row("team-a", "notes", False, 2),
        _row("team-a", "notes", True, 3),
        # Retired before the window.
        _row("team-c", "old", True, 1, "now() - INTERVAL 2 DAY"),
        _row("team-c", "old", False, 2, "now() - INTERVAL 2 DAY"),
        _row("team-c", "live", True, 1),
    )
    since = datetime.now(UTC) - timedelta(days=1)
    retired = await store.retired_since(since, ch=ch)
    assert sorted((s.namespace, s.name, s.active) for s in retired) == [
        ("team-a", "decks", False),
        ("team-b", "wiki", False),
    ]


def _state(org: str, namespace: str, name: str, detail: str, version: int) -> str:
    return (
        "INSERT INTO loom.code_index_state (org, namespace, state_key, detail, version)"
        f" VALUES ('{org}', '{namespace}', 'knowledge_source:{name}', '{detail}', {version})"
    )


@pytest.mark.asyncio
async def test_the_removal_marks_of_an_orgs_sources_are_read_alone() -> None:
    """Each source's newest sync state answers its removal mark across namespaces; a state
    without one, a source with no state and another org's state are left out."""
    mark = '{"source_id": "s1", "at": "2026-01-02T03:04:05+00:00"}'
    ch = LocalCH(
        ddl("code_index_state"),
        _state("o", "team-a", "decks", '{"files": {"a.md": "1"}}', 1),
        _state("o", "team-a", "decks", f'{{"files": {{"a.md": "1"}}, "removal": {mark}}}', 2),
        _state("o", "team-b", "wiki", '{"files": {"b.md": "1"}}', 1),
        _state("other", "team-c", "notes", f'{{"removal": {mark}}}', 1),
    )
    asked = {("team-a", "decks"): "s1", ("team-b", "wiki"): "s2", ("team-c", "notes"): "s3"}
    assert await store.read_removal_marks("o", asked, ch=ch) == {
        ("team-a", "decks"): {"source_id": "s1", "at": "2026-01-02T03:04:05+00:00"}
    }
    assert await store.read_removal_marks("o", {}, ch=ch) == {}


@pytest.mark.asyncio
async def test_reads_through_finds_only_an_active_source_of_the_namespace() -> None:
    def row(namespace: str, name: str, connection: str, active: bool, version: int) -> str:
        return (
            "INSERT INTO loom.knowledge_sources (org, namespace, name, kind, connection_id,"
            f" active, version) VALUES ('o', '{namespace}', '{name}', 'mcp', '{connection}',"
            f" {str(active).lower()}, {version})"
        )

    ch = LocalCH(
        ddl("knowledge_sources"),
        row("team-a", "handbook", "c-live", True, 1),
        # Removed: its newest version is inactive.
        row("team-a", "decks", "c-removed", True, 1),
        row("team-a", "decks", "c-removed", False, 2),
        row("team-b", "notes", "c-elsewhere", True, 1),
    )
    assert await store.reads_through("o", "team-a", ["c-none", "c-live"], ch=ch)
    assert not await store.reads_through("o", "team-a", ["c-removed", "c-elsewhere"], ch=ch)
    assert not await store.reads_through("other", "team-a", ["c-live"], ch=ch)
    assert not await store.reads_through("o", "team-a", [], ch=ch)


def _kinded(
    namespace: str,
    name: str,
    *,
    kind: str = "",
    source_kind: str = "",
    mode: str = "shared",
    active: bool = True,
    org: str = "acme",
    version: int = 1,
) -> str:
    return (
        "INSERT INTO loom.knowledge_sources (org, namespace, name, kind, source_kind,"
        f" credential_mode, active, version) VALUES ('{org}', '{namespace}', '{name}',"
        f" '{kind}', '{source_kind}', '{mode}', {str(active).lower()}, {version})"
    )


@pytest.mark.asyncio
async def test_collection_sources_lists_live_collection_sources_with_the_list_ops_kind() -> None:
    ch = LocalCH(
        ddl("knowledge_sources"),
        _kinded("col-b", "legacy", kind="gdrive"),
        _kinded("col-a", "native", source_kind="notion"),
        # A row that holds both columns answers the newer one.
        _kinded("col-a", "both", kind="gdrive", source_kind="notion"),
        # A worker row, by its kind, by its legacy kind alone and by its mode alone.
        _kinded("col-a", "worker", source_kind="mcp", mode="worker"),
        _kinded("col-a", "worker-legacy", kind="mcp"),
        _kinded("col-a", "worker-mode", source_kind="gdrive", mode="worker"),
        # Removed: its newest version is inactive.
        _kinded("col-a", "removed", kind="gdrive"),
        _kinded("col-a", "removed", kind="gdrive", active=False, version=2),
        _kinded("col-hidden", "wiki", kind="gdrive"),
        _kinded("col-me-dana", "own", kind="gdrive"),
        _kinded("team", "plain", kind="gdrive"),
        _kinded("col-a", "elsewhere", kind="gdrive", org="globex"),
    )
    listed = await store.collection_sources("acme", hidden=["col-hidden"], limit=10, ch=ch)
    assert listed == [
        ("col-a", "both", "notion"),
        ("col-a", "native", "notion"),
        ("col-a", "worker", "mcp"),
        ("col-a", "worker-legacy", "mcp"),
        ("col-a", "worker-mode", "mcp"),
        ("col-b", "legacy", "gdrive"),
    ]
    assert await store.collection_sources("acme", hidden=[], limit=2, ch=ch) == listed[:2]
    shown = await store.collection_sources("acme", hidden=[], limit=10, ch=ch)
    assert shown == [*listed, ("col-hidden", "wiki", "gdrive")]


@pytest.mark.asyncio
async def test_collection_sources_leave_out_more_names_than_one_parameter_carries(
    tmp_path: Path,
) -> None:
    """1,100 hidden collections, their names longer together than one parameter may be,
    read by a client that refuses a longer parameter: one statement lists the readable
    collection's source and neither the first hidden collection's nor the last's. Fails
    when the list is bound whole, and when a name in a later parameter is listed."""
    many = [f"col-{i:04d}".ljust(64, "n") for i in range(1100)]
    ch = FieldBoundCH(
        tmp_path,
        ddl("knowledge_sources"),
        _kinded("col-a", "native", source_kind="notion"),
        _kinded(many[0], "first", kind="gdrive"),
        _kinded(many[-1], "last", kind="gdrive"),
    )
    listed = await store.collection_sources("acme", hidden=many, limit=10, ch=ch)
    assert listed == [("col-a", "native", "notion")]
    assert ch.statements == 1


@pytest.mark.asyncio
async def test_removed_sources_are_the_names_whose_latest_row_is_inactive_by_kind() -> None:
    ch = LocalCH(
        ddl("knowledge_sources"),
        _kinded("team", "live", source_kind="gdrive"),
        _kinded("team", "gone", source_kind="gdrive"),
        _kinded("team", "gone", source_kind="gdrive", active=False, version=2),
        # Its legacy kind column alone names the kind.
        _kinded("docs", "legacy", kind="gdrive", active=False),
        # Added again: its latest row is active.
        _kinded("team", "back", source_kind="gdrive", active=False),
        _kinded("team", "back", source_kind="gdrive", version=2),
        _kinded("team", "notes", source_kind="notion", active=False),
        # The merged kind is the newer column's: not a removed Drive source.
        _kinded("team", "moved", kind="gdrive", source_kind="notion", active=False),
    )
    found = await store.removed_sources(["gdrive"], ch=ch)
    assert [(s.namespace, s.name, s.kind, s.active) for s in found] == [
        ("docs", "legacy", "gdrive", False),
        ("team", "gone", "gdrive", False),
    ]
    assert await store.removed_sources([], ch=ch) == []


@pytest.mark.asyncio
async def test_a_namespace_claimed_at_signup_is_told_from_a_shared_one() -> None:
    def _ns(name: str, owner: str, tags: str = "[]") -> str:
        return (
            "INSERT INTO loom.namespaces (org, namespace, owner_email, active, tags)"
            f" VALUES ('o', '{name}', '{owner}', true, {tags})"
        )

    ch = LocalCH(
        ddl("namespaces"),
        _ns("alice-notes", "alice-notes"),
        _ns("team", "bob@x.com"),
        _ns("agent-7", "agent-7", "['agent']"),
        "INSERT INTO loom.namespaces (org, namespace, owner_email, active, tags)"
        " VALUES ('o', 'gone', 'gone', false, [])",
    )
    assert await store.directory_row("o", "alice-notes", ch=ch) == (False, True)
    assert await store.directory_row("o", "team", ch=ch) == (False, False)
    # An agent sign-up's namespace (its own owner) is its own too.
    assert await store.directory_row("o", "agent-7", ch=ch) == (False, True)
    assert await store.directory_row("o", "gone", ch=ch) == (True, False)
    assert await store.directory_row("o", "unregistered", ch=ch) == (False, False)


def _step_13_queries() -> list[str]:
    """The two SELECTs upgrade step 13 tells an operator to run."""
    page = (Path(__file__).resolve().parents[2] / "docs/operations/upgrades.md").read_text()
    step = page.split("13. Moving to a build that keeps document sources", 1)[1]
    blocks = step.split("```sql")[1:3]
    return [b.split("```", 1)[0].strip() for b in blocks]


def _erasure(scope_type: str, scope_value: str, step: str, completed: str = "+") -> str:
    """A completed erasure; `completed` "+" an hour after the sources were added, "-" before."""
    value = scope_value.replace("'", "\\'")
    return (
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, status,"
        f" steps_completed, requested_at, completed_at) VALUES (generateUUIDv4(), 'o',"
        f" '{scope_type}', '{value}', 'completed', ['{step}'], now(),"
        f" now() {completed} INTERVAL 1 HOUR)"
    )


def _namespace(name: str, active: bool) -> str:
    return (
        "INSERT INTO loom.namespaces (org, namespace, owner_email, active)"
        f" VALUES ('o', '{name}', 'a@x', {str(active).lower()})"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("seeded", [False, True])
async def test_upgrade_step_13_lists_the_sources_an_older_build_left(seeded: bool) -> None:
    rows = [
        _row("team-gone", "decks", True, 1),
        _row("team-live", "notes", True, 1),
        _namespace("team-gone", False),
        _namespace("team-live", True),
        _erasure("namespace_list", '{"namespaces": ["team-live"]}', "memory.tombstone"),
        _row("team-array", "decks", True, 1),
        _erasure("namespace_list", '["team-array"]', "memory.tombstone"),
        _row("team-one", "decks", True, 1),
        _erasure("namespace", "team-one", "memory.tombstone"),
        # Retired since (its namespace deleted on the newer build): still listed.
        _row("team-retired", "decks", True, 1),
        _row("team-retired", "decks", False, 2, updated="now() + INTERVAL 2 HOUR"),
        # Retired before the older build's erasure: it wrote nothing back, so not listed.
        _row("team-before", "decks", True, 1),
        _row("team-before", "decks", False, 2),
        _erasure("namespace", "team-before", "memory.tombstone"),
        _erasure("namespace", "team-retired", "memory.tombstone"),
        # This build's erasure retired its sources itself: not listed.
        _row("team-new", "decks", True, 1),
        _row("team-new", "decks", False, 2),
        _erasure("namespace", "team-new", "knowledge_sources.retire"),
        # An older build added it during this build's erasure, after the retirement.
        _row("team-mixed", "decks", True, 1),
        _erasure("namespace", "team-mixed", "knowledge_sources.retire"),
        # Erased before its source was added: the erasure never covered it.
        _row("team-later", "decks", True, 1),
        _erasure("namespace", "team-later", "memory.tombstone", completed="-"),
    ]
    ch = LocalCH(
        ddl("knowledge_sources"),
        ddl("namespaces"),
        ddl("erasure_requests"),
        *(rows if seeded else []),
    )
    deleted, erased = _step_13_queries()
    on_deleted = await ch.query_all(deleted)
    covered = await ch.query_all(erased)
    if seeded:
        assert [(r["namespace"], r["name"]) for r in on_deleted] == [("team-gone", "decks")]
        listed = sorted((r["namespace"], r["name"]) for r in covered)
        assert listed == [
            ("team-array", "decks"),
            ("team-live", "notes"),
            ("team-mixed", "decks"),
            ("team-one", "decks"),
            ("team-retired", "decks"),
        ]
    else:
        assert on_deleted == [] and covered == []


@pytest.mark.asyncio
async def test_a_source_add_waits_only_for_namespace_erasures_that_will_still_run() -> None:
    from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX, REPLAY_PENDING_REASON
    from server.erasure.store import ledger

    def _row(scope_type: str, value: str, status: str, reason: str = "") -> str:
        return (
            "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, status,"
            f" failure_reason, requested_at) VALUES (generateUUIDv4(), 'o', '{scope_type}',"
            f" '{value}', '{status}', '{reason}', now())"
        )

    ch = LocalCH(
        ddl("erasure_requests"),
        _row("namespace", "running", "in_progress"),
        _row("namespace_list", '["queued"]', "queued"),
        _row("namespace", "retrying", "failed", "backend down"),
        _row("namespace", "abandoned", "failed", f"{ABANDONED_REASON_PREFIX} after 5 attempts"),
        _row("namespace", "replay", "failed", REPLAY_PENDING_REASON),
        _row("namespace", "done", "completed"),
        _row("user_id", "alice", "in_progress"),
    )
    rows = await ledger.open_namespace_erasures("o", ch=ch)
    assert sorted(r["scope_value"] for r in rows) == ['["queued"]', "retrying", "running"]


@pytest.mark.asyncio
async def test_the_sample_of_a_source_draws_only_the_copies_the_label_scope_admits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the sample's statement keeps the plain namespace filter: a copy the
    caller's label scope leaves out would take one of the places the draw has."""
    entry = "finance#0:default_label"
    one, two, three = (f"doc://made-up/{n}" for n in ("one", "two", "three"))

    def copy(uri: str, *removed: str) -> str:
        return (
            "INSERT INTO loom.documents (org, namespace, source_uri, tags, actor, version,"
            f" reach_removed) VALUES ('org-a', 'a', '{uri}', ['source:plans'],"
            f" '{store.SYNC_WORKER_ACTOR}', 1, {list(removed)})"
        )

    ch = LocalCH(ddl("documents"), copy(one, entry), copy(two), copy(three))
    # no loader: the plain filter of the namespace, in the hash order of the addresses
    monkeypatch.setattr(label_scope, "_loader", None)
    assert await store.sample_source_uris("org-a", "a", "source:plans", 2, ch=ch) == [one, three]
    assert await store.sample_source_uris("org-a", "b", "source:plans", 2, ch=ch) == []
    assert await store.sample_source_uris("org-b", "a", "source:plans", 2, ch=ch) == []

    async def hiding(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={"a": (entry,)})

    monkeypatch.setattr(label_scope, "_loader", hiding)
    assert await store.sample_source_uris("org-a", "a", "source:plans", 2, ch=ch) == [three, two]
    # a scope the caller passes decides in place of the request's
    every = label_scope.every_row("a")
    assert await store.sample_source_uris("org-a", "a", "source:plans", 2, labels=every, ch=ch) == [
        one,
        three,
    ]
    # and names the sampled namespace alone
    with pytest.raises(ValueError, match="its namespace alone"):
        await store.sample_source_uris("org-a", "b", "source:plans", 2, labels=every, ch=ch)
    for wider in (label_scope.every_row("a", "b"), LabelScope(targets=None)):
        with pytest.raises(ValueError, match="its namespace alone"):
            await store.sample_source_uris("org-a", "a", "source:plans", 2, labels=wider, ch=ch)


@pytest.mark.asyncio
async def test_the_sample_of_a_source_reads_on_past_the_last_address_of_a_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page drawn `after` an address starts anywhere but at the next address
    in hash order, or lets in a copy the label scope leaves out: the pages a draw reads
    past the last address of each, to the short one, are the whole sample in its order,
    each copy once, and a copy the scope leaves out is on none of them."""
    entry = "finance#0:default_label"
    uris = [f"doc://made-up/{n}" for n in range(8)]

    def copy(uri: str, *removed: str) -> str:
        return (
            "INSERT INTO loom.documents (org, namespace, source_uri, tags, actor, version,"
            f" reach_removed) VALUES ('org-a', 'a', '{uri}', ['source:plans'],"
            f" '{store.SYNC_WORKER_ACTOR}', 1, {list(removed)})"
        )

    ch = LocalCH(ddl("documents"), *(copy(u) for u in uris[1:]), copy(uris[0], entry))

    async def hiding(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={"a": (entry,)})

    monkeypatch.setattr(label_scope, "_loader", hiding)
    whole = await store.sample_source_uris("org-a", "a", "source:plans", 10, ch=ch)
    assert sorted(whole) == uris[1:]
    pages: list[list[str]] = []
    after: str | None = None
    while page := await store.sample_source_uris(
        "org-a", "a", "source:plans", 3, after=after, ch=ch
    ):
        pages.append(page)
        after = page[-1]
    assert [len(p) for p in pages] == [3, 3, 1]
    assert [u for p in pages for u in p] == whole
