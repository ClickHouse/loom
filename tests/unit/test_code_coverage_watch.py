"""code.coverage.watch / code.coverage.unwatch and the code_coverage_notify
worker: one `code.coverage.ready` event per watched commit once every index
tier covers it, over a real git history and stub ClickHouse repositories."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api import models_coverage_watch as ops
from server.code.app import coverage_watch as h
from server.code.app import watches as svc
from server.code.app.index import commit_coverage as cc
from server.code.domain.coverage_watch import CoverageWatch
from server.code.domain.index.remote import path_repo_name
from server.code.store import coverage_watches as wrepo
from server.code.store import pg_coverage_watches as pg_watches
from server.code.workers import coverage_notify as code_coverage_notify
from server.core.errors import AuthInsufficientError, NotFoundError, ValidationError
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.claims_fake import memory_claims
from tests.unit.code_fixtures import repo_config

ORG, NS, INBOX = "acme", "code-app", "reviewer-bot"
# The server clock task events are stamped from, far from any host clock.
SERVER_NOW_US = 1_800_000_000_000_000


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
            "HOME": str(cwd),
            "PATH": "/usr/bin:/bin",
        },
    ).stdout.strip()


class Fake:
    """The watch table (replacing by key like FINAL would), task_events, the
    index state and the inbox registry."""

    def __init__(self, git_dir: str) -> None:
        self.git_dir = git_dir
        self.watches: dict[tuple[str, str, str, str], CoverageWatch] = {}
        self.events: list[dict[str, Any]] = []
        self.state: dict[str, dict[str, Any]] = {}
        # the build files of the indexed head's tree, as the ingest pass published them
        self.tree: set[str] = {"CMakeLists.txt"}
        # the live file rows, when a writer of a later commit has changed them
        self.live: set[str] | None = None
        self.inboxes = {(ORG, INBOX): {"org": ORG, "inbox": INBOX, "owner_namespace": "bots"}}
        self.fail_watch_writes = 0

    def set_heads(self, fast: str, clang: str) -> None:
        self.state = {"git_head": {"value": fast}, "scip_commit": {"value": clang}}

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """The state, with the tree the ingest pass published with the head: `tree`'s
        build files, unless a test sets that row itself."""
        from server.code.app.index.producer_inference import TREE_KEY, infer_producers

        head = str((self.state.get("git_head") or {}).get("value") or "")
        if TREE_KEY in self.state or not head:
            return self.state
        published = f"{head}:{_scope()}:{','.join(infer_producers(self.tree))}"
        return {**self.state, TREE_KEY: {"value": published}}

    async def fetch_watch(self, org, ns, sha, inbox):
        row = self.watches.get((org, ns, sha, inbox))
        return None if row is None or row.is_deleted else row

    async def pending_watches(self, *, limit=5000, refused=()):
        rows = [r for r in self.watches.values() if not r.is_deleted]
        return [r for r in rows if r.delivered_at is None][:limit]

    async def insert_watch_version(self, row):
        if self.fail_watch_writes:
            self.fail_watch_writes -= 1
            raise RuntimeError("process died")
        key = (row.org, row.namespace, row.commit_sha, row.inbox)
        old = self.watches.get(key)
        if old is None or row.version > old.version:
            self.watches[key] = row

    async def ready_event_exists(self, org, inbox, task_id):
        await asyncio.sleep(0.01)  # a racing delivery runs meanwhile
        return any(
            e["org"] == org and e["inbox"] == inbox and e["task_id"] == task_id for e in self.events
        )

    async def insert_ready_event(self, row):
        self.events.append(dict(row))
        return True

    async def fetch_inbox(self, org, inbox):
        return self.inboxes.get((org, inbox))


@pytest.fixture()
def history(tmp_path: Path) -> tuple[str, list[str]]:
    _git(tmp_path, "init", "-q", "-b", "master")
    shas = []
    for name in "ABC":
        (tmp_path / "f").write_text(name)
        _git(tmp_path, "add", "f")
        _git(tmp_path, "commit", "-q", "-m", name)
        shas.append(_git(tmp_path, "rev-parse", "HEAD"))
    cc.reset()
    return str(tmp_path / ".git"), shas


def _scope() -> str:
    """The `tree_scope` of the entry the `fake` fixture registers."""
    from server.code.app.index.producer_inference import tree_scope
    from server.code.domain.index import repos

    cfg = repos.repo_for_namespace(ORG, NS)
    assert cfg is not None
    return tree_scope(cfg)


@pytest.fixture()
def fake(history: tuple[str, list[str]], monkeypatch: pytest.MonkeyPatch) -> Fake:
    from server.code.domain.index import repos
    from server.code.store import index as code_repo
    from server.tasks.store import repo as tasks_repo

    f = Fake(history[0])
    for name in (
        "fetch_watch",
        "pending_watches",
        "insert_watch_version",
        "ready_event_exists",
        "insert_ready_event",
    ):
        monkeypatch.setattr(wrepo, name, getattr(f, name))
    monkeypatch.setattr(tasks_repo, "fetch_inbox", f.fetch_inbox)

    async def server_version(floor: int = 0) -> int:
        return SERVER_NOW_US

    monkeypatch.setattr(tasks_repo, "server_version", server_version)
    memory_claims(monkeypatch)

    class _State:
        async def all_state(self, org, ns):
            return f.snapshot()

        async def get_state(self, org, ns, key):
            return str((f.snapshot().get(key) or {}).get("value") or "")

        async def all_state_many(self, pairs):
            return {p: f.snapshot() for p in pairs}

        async def live_paths_present(self, org, ns, paths):
            return {p for p in paths if p in (f.tree if f.live is None else f.live)}

        async def live_paths_named(self, org, ns, name, *, limit):
            live = f.tree if f.live is None else f.live
            return [p for p in live if p.rsplit("/", 1)[-1] == name][:limit]

    monkeypatch.setattr(code_repo, "CodeRepo", _State)
    cfg = repo_config(org=ORG, namespace=NS, git_dir=f.git_dir, scip_producer="clang")
    monkeypatch.setattr(
        repos, "repo_for_namespace", lambda o, n: cfg if (o, n) == (ORG, NS) else None
    )
    return f


def _watch(commit: str, **over: Any) -> ops.CodeCoverageWatchInput:
    return ops.CodeCoverageWatchInput(
        **{"org": ORG, "namespace": NS, "commit": commit, "inbox": INBOX, **over}
    )


def test_both_ops_are_registered_viewer_ops() -> None:
    for name in ("code.coverage.watch", "code.coverage.unwatch"):
        assert OPERATIONS_BY_NAME[name].required_role.name == "VIEWER"


@pytest.mark.asyncio
async def test_watch_then_the_pass_once_covered_emits_one_event(
    fake: Fake, history: tuple[str, list[str]]
) -> None:
    _, (a, b, c) = history
    fake.set_heads(fast=c, clang=a)  # the compiler tier has not reached B
    out = await h.handle_code_coverage_watch(_watch(b))
    assert not out.ready and not out.emitted and out.delivered_at is None
    assert out.commit_coverage is not None and out.commit_coverage.waiting_on == ["C++"]
    assert out.event_id == wrepo.event_id(ORG, NS, b, INBOX)

    got = await code_coverage_notify.run_pass()
    assert (got.pending, got.delivered, got.emitted) == (1, 0, 0) and not fake.events

    fake.set_heads(fast=c, clang=b)
    got = await code_coverage_notify.run_pass()
    assert (got.delivered, got.emitted) == (1, 1)
    [event] = fake.events
    assert event["event"] == "code.coverage.ready" and event["inbox"] == INBOX
    assert event["task_id"] == out.event_id
    # seq / ts from the server clock, so the task cursors order it across replicas
    assert event["seq"] == event["version"] == SERVER_NOW_US
    assert event["ts"] == datetime.fromtimestamp(SERVER_NOW_US / 1e6, UTC).replace(tzinfo=None)
    payload = json.loads(event["patch"])
    assert payload["namespace"] == NS and payload["commit"] == b
    assert payload["tiers"] == [{"producer": "clang", "label": "C++", "watermark": b}]
    assert fake.watches[(ORG, NS, b, INBOX)].delivered_at is not None

    # a second pass has nothing pending and emits nothing
    got = await code_coverage_notify.run_pass()
    assert (got.pending, got.emitted) == (0, 0) and len(fake.events) == 1


@pytest.mark.asyncio
async def test_a_workers_pod_delivers_only_the_watches_of_its_shards_entries(
    fake: Fake, history: tuple[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """In Postgres mode another workers pod holds this entry's mirror: it delivers."""
    from server.code.app.index import shards

    _, (a, b, c) = history
    fake.set_heads(fast=c, clang=c)
    fake.watches[(ORG, NS, b, INBOX)] = svc.new_watch(ORG, NS, b, INBOX, "bot")
    asked: list[list[tuple[str, str]]] = []

    async def theirs(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
        asked.append(list(pairs))
        return []

    monkeypatch.setattr(shards, "owned_namespaces", theirs)
    got = await code_coverage_notify.run_pass()
    assert (got.pending, got.delivered) == (0, 0) and not fake.events
    assert asked == [[(ORG, NS)]]


@pytest.mark.asyncio
async def test_a_tier_excluded_after_it_ran_holds_back_no_watch(
    fake: Fake, history: tuple[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Go indexed up to A before the entry excluded it, and its watermark never moves
    again: a commit the fast and C++ tiers cover is delivered."""
    from server.code.domain.index import repos

    _, (a, b, c) = history
    cfg = dataclasses.replace(repos.repo_for_namespace(ORG, NS), scip_excluded_producers=("go",))
    monkeypatch.setattr(
        repos, "repo_for_namespace", lambda o, n: cfg if (o, n) == (ORG, NS) else None
    )
    fake.state = {
        "git_head": {"value": c},
        "scip_commit": {"value": b},
        "scip_commit_go": {"value": a},
    }
    out = await h.handle_code_coverage_watch(_watch(b))
    assert out.commit_coverage is not None and out.commit_coverage.waiting_on == []
    assert out.ready and out.emitted and len(fake.events) == 1


@pytest.mark.asyncio
async def test_a_tier_whose_last_build_file_went_holds_back_no_watch(
    fake: Fake, history: tuple[str, list[str]]
) -> None:
    """The tree called for Go, which indexed up to A, until C removed the last go.mod.
    The Go worker stops there, so the first pass at C delivers a watch on B that the
    fast and C++ tiers cover, while the tree read at B is still fresh."""
    _, (a, b, c) = history
    fake.tree = {"CMakeLists.txt", "tools/go.mod"}
    fake.state = {
        "git_head": {"value": b},
        "scip_commit": {"value": b},
        "scip_commit_go": {"value": a},
    }
    out = await h.handle_code_coverage_watch(_watch(b))
    assert out.commit_coverage is not None and out.commit_coverage.waiting_on == ["Go"]

    fake.tree = {"CMakeLists.txt"}
    fake.state["git_head"] = {"value": c}
    got = await svc.notify_once()
    assert (got.delivered, got.emitted) == (1, 1) and len(fake.events) == 1
    out = await h.handle_code_coverage_watch(_watch(b))
    assert out.commit_coverage is not None and out.commit_coverage.waiting_on == []


@pytest.mark.asyncio
async def test_a_tier_whose_build_file_returns_holds_back_the_watch(
    fake: Fake, history: tuple[str, list[str]]
) -> None:
    """A has no go.mod and Go's watermark stays at A. B adds a go.mod, so once the fast
    and C++ tiers reach B the watch on B waits for Go, while the tree read at A is still
    fresh."""
    _, (a, b, _) = history
    fake.state = {
        "git_head": {"value": a},
        "scip_commit": {"value": a},
        "scip_commit_go": {"value": a},
    }
    out = await h.handle_code_coverage_watch(_watch(b))
    assert not out.ready

    fake.tree = {"CMakeLists.txt", "go.mod"}
    fake.state["git_head"] = fake.state["scip_commit"] = {"value": b}
    got = await svc.notify_once()
    assert (got.delivered, got.emitted) == (0, 0) and not fake.events
    out = await h.handle_code_coverage_watch(_watch(b))
    assert out.commit_coverage is not None and out.commit_coverage.waiting_on == ["Go"]

    fake.state["scip_commit_go"] = {"value": b}
    got = await svc.notify_once()
    assert (got.delivered, got.emitted) == (1, 1) and len(fake.events) == 1


@pytest.mark.asyncio
async def test_a_tier_before_its_first_run_holds_back_the_watch(
    fake: Fake, history: tuple[str, list[str]]
) -> None:
    """B adds the tree's first go.mod, so Go is selected at B with no watermark yet. A
    watch on B waits through every pass until Go's first run indexes B."""
    _, (_, b, _) = history
    fake.tree = {"CMakeLists.txt", "go.mod"}
    fake.state = {"git_head": {"value": b}, "scip_commit": {"value": b}}
    out = await h.handle_code_coverage_watch(_watch(b))
    assert not out.ready and not out.emitted
    assert out.commit_coverage is not None and out.commit_coverage.waiting_on == ["Go"]
    for _ in range(2):
        got = await svc.notify_once()
        assert (got.pending, got.delivered, got.emitted) == (1, 0, 0) and not fake.events

    fake.state["scip_commit_go"] = {"value": b}
    got = await svc.notify_once()
    assert (got.delivered, got.emitted) == (1, 1) and len(fake.events) == 1


@pytest.mark.asyncio
async def test_a_previous_build_ingesting_the_next_commit_does_not_make_the_head_ready(
    fake: Fake, history: tuple[str, list[str]]
) -> None:
    """A has a go.mod and Go has indexed only up to the commit before it. A previous build
    ingests B, which deletes the go.mod: it writes B's file rows before it publishes
    anything, so the live paths hold no go.mod while `git_head` still names A. The watch on
    A waits for Go on the tree published with A."""
    _, (before, a, _) = history
    fake.live = {"CMakeLists.txt"}  # B's rows: the go.mod is tombstoned
    fake.state = {
        "git_head": {"value": a},
        "scip_commit": {"value": a},
        "scip_commit_go": {"value": before},
        "tree_producers": {"value": f"{a}:{_scope()}:go,clang"},
    }
    out = await h.handle_code_coverage_watch(_watch(a))
    assert not out.ready and not out.emitted
    assert out.commit_coverage is not None and out.commit_coverage.waiting_on == ["Go"]
    got = await svc.notify_once()
    assert (got.delivered, got.emitted) == (0, 0) and not fake.events


@pytest.mark.asyncio
async def test_a_tree_published_with_another_commit_does_not_decide_the_tiers(
    fake: Fake, history: tuple[str, list[str]]
) -> None:
    """A writer that publishes no tree (a previous build, a reset) moved the head to B, so
    the row still names A, whose tree has no go.mod. B is judged on every tier the entry
    may run, so Go is waited on."""
    from server.code.domain.index import repos

    _, (a, b, _) = history
    fake.state = {
        "git_head": {"value": b},
        "scip_commit": {"value": b},
        "tree_producers": {"value": f"{a}:{_scope()}:clang"},
    }
    out = await h.handle_code_coverage_watch(_watch(b))
    assert not out.ready and out.commit_coverage is not None
    assert "Go" in out.commit_coverage.waiting_on
    assert "go" in await svc.running_tiers(repos.repo_for_namespace(ORG, NS), fake.state)


@pytest.mark.asyncio
async def test_a_crash_between_the_event_and_the_watch_update_does_not_duplicate(
    fake: Fake, history: tuple[str, list[str]]
) -> None:
    _, (a, b, c) = history
    fake.set_heads(fast=c, clang=a)
    await h.handle_code_coverage_watch(_watch(b))
    fake.set_heads(fast=c, clang=c)
    fake.fail_watch_writes = 1  # the event lands, the delivered version does not
    got = await code_coverage_notify.run_pass()
    assert got.delivered == 0 and len(fake.events) == 1
    assert fake.watches[(ORG, NS, b, INBOX)].delivered_at is None

    got = await code_coverage_notify.run_pass()
    assert (got.delivered, got.emitted) == (1, 0) and len(fake.events) == 1
    assert fake.watches[(ORG, NS, b, INBOX)].delivered_at is not None


@pytest.mark.asyncio
async def test_two_racing_deliveries_report_one_emitted_event(
    fake: Fake, history: tuple[str, list[str]]
) -> None:
    from server.code.domain.index import repos

    _, (a, b, c) = history
    fake.set_heads(fast=c, clang=a)
    await h.handle_code_coverage_watch(_watch(b))
    fake.set_heads(fast=c, clang=c)
    watch = fake.watches[(ORG, NS, b, INBOX)]
    cfg = repos.repo_for_namespace(ORG, NS)
    coverage = await svc.coverage_for(cfg, b, fake.state, ("clang",))

    # The event check yields, so without the delivery's lease both deliverers
    # would check before either posted.
    (first, _), (second, _) = await asyncio.gather(
        svc.deliver(watch, coverage), svc.deliver(watch, coverage)
    )
    assert (first, second) == (True, False) and len(fake.events) == 1


@pytest.mark.asyncio
async def test_a_delivery_whose_lease_is_held_or_unavailable_posts_nothing(
    fake: Fake, history: tuple[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import leases
    from server.core.errors import PreconditionFailedError

    _, (a, b, c) = history
    fake.set_heads(fast=c, clang=a)
    await h.handle_code_coverage_watch(_watch(b))
    watch = fake.watches[(ORG, NS, b, INBOX)]

    async def still_held(name: str, **_: Any) -> None:
        return None  # another delivery kept the event past the wait

    monkeypatch.setattr(leases, "take", still_held)
    with pytest.raises(PreconditionFailedError) as held:
        await svc.deliver(watch, {"tiers": []})
    assert held.value.status_code == 409

    async def keeper_down(name: str, **_: Any) -> None:
        raise leases.LeaseUnavailable("the lease store did not answer", operation=name)

    monkeypatch.setattr(leases, "take", keeper_down)
    with pytest.raises(leases.LeaseUnavailable) as down:
        await svc.deliver(watch, {"tiers": []})
    assert down.value.status_code == 503
    assert not fake.events
    assert fake.watches[(ORG, NS, b, INBOX)].delivered_at is None


@pytest.mark.asyncio
async def test_two_racing_first_watches_post_one_event(
    fake: Fake, history: tuple[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A client retry after a timeout: both calls missed the watch and the
    # event, so each built its own watch (with its own version) and delivered.
    _, (a, b, c) = history
    fake.set_heads(fast=c, clang=c)

    async def nothing_yet(*args: Any) -> None:
        return None

    monkeypatch.setattr(wrepo, "fetch_watch", nothing_yet)
    first, second = await asyncio.gather(
        h.handle_code_coverage_watch(_watch(b)), h.handle_code_coverage_watch(_watch(b))
    )
    # Either may take the lease first; exactly one emits.
    assert sorted([first.emitted, second.emitted]) == [False, True]
    assert len(fake.events) == 1


@pytest.mark.asyncio
async def test_watching_a_covered_commit_emits_at_once_and_a_rewatch_does_not(
    fake: Fake, history: tuple[str, list[str]]
) -> None:
    _, (a, b, c) = history
    fake.set_heads(fast=c, clang=c)
    out = await h.handle_code_coverage_watch(_watch(a[:10]))  # an abbreviation resolves
    assert out.commit == a and out.ready and out.emitted and out.delivered_at is not None
    assert len(fake.events) == 1
    again = await h.handle_code_coverage_watch(_watch(a))
    assert again.ready and not again.emitted and len(fake.events) == 1
    assert (await code_coverage_notify.run_pass()).pending == 0


@pytest.mark.asyncio
async def test_a_commit_the_index_has_not_reached_is_watched_by_its_full_sha(
    fake: Fake, history: tuple[str, list[str]]
) -> None:
    """The mirror runs ahead of the index. Until the index reaches a commit the answer
    is the one for a commit the mirror lacks: an abbreviation does not resolve, the
    coverage names no tier, and a compiler tier already past the commit says nothing."""
    _, (a, _b, c) = history
    fake.set_heads(fast=a, clang=c)
    with pytest.raises(ValidationError, match="not in the mirror yet"):
        await h.handle_code_coverage_watch(_watch(c[:10]))
    args = {"org": ORG, "namespace": NS, "commit": c[:10], "inbox": INBOX}
    with pytest.raises(ValidationError, match="not in the mirror yet"):
        await h.handle_code_coverage_unwatch(ops.CodeCoverageUnwatchInput(**args))
    out = await h.handle_code_coverage_watch(_watch(c))
    assert out.commit == c and not out.ready and not out.emitted
    coverage = out.commit_coverage
    assert coverage is not None and not coverage.in_mirror and coverage.fast is None
    assert [t.covered for t in coverage.tiers] == [None]
    assert coverage.waiting_on == ["commit not in the index's mirror yet"]
    unknown = await svc.coverage_for(
        repo_config(org=ORG, namespace=NS, git_dir=fake.git_dir, scip_producer="clang"),
        "f" * 40,
        fake.state,
        ("clang",),
    )
    assert coverage.model_dump() == {**unknown, "commit": c}

    fake.set_heads(fast=c, clang=c)
    got = await code_coverage_notify.run_pass()
    assert (got.delivered, got.emitted) == (1, 1) and len(fake.events) == 1


@pytest.mark.asyncio
async def test_unwatch_drops_the_watch(fake: Fake, history: tuple[str, list[str]]) -> None:
    _, (a, b, c) = history
    fake.set_heads(fast=a, clang=a)
    await h.handle_code_coverage_watch(_watch(c))
    args = {"org": ORG, "namespace": NS, "commit": c, "inbox": INBOX}
    out = await h.handle_code_coverage_unwatch(ops.CodeCoverageUnwatchInput(**args))
    assert out.removed
    fake.set_heads(fast=c, clang=c)
    got = await code_coverage_notify.run_pass()
    assert got.pending == 0 and not fake.events
    out = await h.handle_code_coverage_unwatch(ops.CodeCoverageUnwatchInput(**args))
    assert not out.removed


@pytest.mark.asyncio
async def test_refusals(
    fake: Fake, history: tuple[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import authz

    _, (a, _b, _c) = history
    fake.set_heads(fast=a, clang=a)
    with pytest.raises(NotFoundError):
        await h.handle_code_coverage_watch(_watch(a, inbox="nobody"))
    with pytest.raises(NotFoundError):
        await h.handle_code_coverage_watch(_watch(a, namespace="code-unknown"))
    with pytest.raises(ValidationError):
        await h.handle_code_coverage_watch(_watch("0123456789abcdef"))  # not in the mirror
    with pytest.raises(ValidationError):
        await h.handle_code_coverage_watch(_watch("zzzzzzzz"))

    async def _viewer_only(org, ns, role, *, hides_answer=True):
        return role.name == "VIEWER"

    monkeypatch.setattr(authz, "row_in_scope", _viewer_only)
    with pytest.raises(AuthInsufficientError, match="inbox"):
        await h.handle_code_coverage_watch(_watch(a))

    async def _no_inbox_access(org, ns, role, *, hides_answer=True):
        return ns == NS  # the code namespace only: the inbox's owner is unreadable

    monkeypatch.setattr(authz, "row_in_scope", _no_inbox_access)
    with pytest.raises(NotFoundError, match="not registered"):
        await h.handle_code_coverage_watch(_watch(a))  # never confirms the inbox exists

    async def _no_code_access(org, ns, role, *, hides_answer=True):
        return ns != NS

    monkeypatch.setattr(authz, "row_in_scope", _no_code_access)
    with pytest.raises(AuthInsufficientError, match="code namespace"):
        await h.handle_code_coverage_watch(_watch(a))
    with pytest.raises(AuthInsufficientError):
        await h.handle_code_coverage_unwatch(
            ops.CodeCoverageUnwatchInput(org=ORG, namespace=NS, commit=a, inbox=INBOX)
        )
    assert not fake.watches and not fake.events


def test_the_event_id_is_fixed_per_commit_and_inbox() -> None:
    one = wrepo.event_id(ORG, NS, "a" * 40, INBOX)
    assert one == wrepo.event_id(ORG, NS, "a" * 40, INBOX)
    assert one != wrepo.event_id(ORG, NS, "a" * 40, "other-inbox")
    assert svc.ACTOR.startswith("process:")


def test_a_watch_carries_every_column_of_the_table() -> None:
    assert tuple(f.name for f in dataclasses.fields(CoverageWatch)) == wrepo.WATCH_FIELDS


@pytest.mark.asyncio
@pytest.mark.parametrize("worker", [False, True], ids=["lite", "lite-worker"])
async def test_a_tier_nothing_here_can_run_holds_back_no_watch(
    fake: Fake, history: tuple[str, list[str]], monkeypatch: pytest.MonkeyPatch, worker: bool
) -> None:
    """The default Lite profile runs no compiler worker and applies no upload, so nothing
    gives Python its first run: the watch on the head the fast and C++ tiers reached is
    delivered. With the Python worker on, it waits for that run."""
    from server.settings import LITE_DEFAULTS, settings

    _, (_, b, _) = history
    monkeypatch.setattr(settings, "storage", "chdb")
    for name, value in LITE_DEFAULTS.items():
        if name.startswith("code_scip_") and name.endswith("_enabled"):
            monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(settings, "code_scip_apply_enabled", False)
    monkeypatch.setattr(settings, "code_scip_py_delta_enabled", worker)
    fake.tree = {"CMakeLists.txt", "pyproject.toml"}
    fake.state = {"git_head": {"value": b}, "scip_commit": {"value": b}}
    out = await h.handle_code_coverage_watch(_watch(b))
    assert out.commit_coverage is not None
    if worker:
        assert not out.ready and out.commit_coverage.waiting_on == ["Python"]
        got = await svc.notify_once()
        assert (got.delivered, got.emitted) == (0, 0) and not fake.events
    else:
        assert out.ready and out.emitted and len(fake.events) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("by_path", [False, True], ids=["branch-of-a-mirror", "added-by-path"])
@pytest.mark.parametrize("host", ["no-sandbox", "sandbox", "signed-in", "unlisted"])
async def test_a_first_run_the_entry_cannot_get_here_holds_back_no_watch(
    fake: Fake,
    history: tuple[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    by_path: bool,
) -> None:
    """Loom Lite with code_scip_full on and uploads off, an entry added through
    `code.repo.add` over a local mirror whose tree has a root CMakeLists.txt. Without the
    sandbox code_scip_full skips it, so the watch on the head the fast tier reached is
    delivered. With the sandbox it waits for C++'s first run. No worker reads an entry added
    by path without the sandbox, the Python one, which builds nothing, included, nor once
    sign-in is on or its directory is off LOOM_CODE_LOCAL_ROOTS."""
    from server.code.app.index import local_paths
    from server.code.app.index import sandbox as sandbox_mod
    from server.code.domain.index import repos
    from server.settings import LITE_DEFAULTS, settings

    _, (_, b, _) = history
    monkeypatch.setattr(settings, "storage", "chdb")
    for name, value in LITE_DEFAULTS.items():
        if name.startswith("code_scip_") and name.endswith("_enabled"):
            monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(settings, "code_scip_apply_enabled", False)
    monkeypatch.setattr(settings, "code_scip_full_enabled", True)
    monkeypatch.setattr(settings, "code_scip_py_delta_enabled", True)
    monkeypatch.setattr(sandbox_mod, "_available", host != "no-sandbox")
    monkeypatch.setattr(local_paths, "single_user_only", lambda: host != "signed-in")
    roots = "" if host == "unlisted" else str(Path(fake.git_dir).parent)
    monkeypatch.setattr(settings, "code_local_roots", roots)
    cfg = dataclasses.replace(
        repos.repo_for_namespace(ORG, NS), source="registry", git_remote=fake.git_dir
    )
    if by_path:
        cfg = dataclasses.replace(cfg, repo=path_repo_name(fake.git_dir))
    monkeypatch.setattr(
        repos, "repo_for_namespace", lambda o, n: cfg if (o, n) == (ORG, NS) else None
    )
    fake.tree = {"pyproject.toml" if by_path else "CMakeLists.txt"}
    fake.state = {"git_head": {"value": b}}
    out = await h.handle_code_coverage_watch(_watch(b))
    assert out.commit_coverage is not None
    if host != "no-sandbox" and not (by_path and host in ("signed-in", "unlisted")):
        waits = ["C++", "Python"] if by_path else ["C++"]
        assert not out.ready and out.commit_coverage.waiting_on == waits
        assert (await svc.notify_once()).emitted == 0 and not fake.events
    else:
        assert out.ready and out.emitted and len(fake.events) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "storage", "waits"),
    [("darwin", "chdb", False), ("linux", "chdb", True), ("darwin", "clickhouse", True)],
    ids=["lite-macos", "lite-linux", "server-macos"],
)
async def test_a_tier_this_platform_cannot_run_holds_back_no_watch(
    fake: Fake,
    history: tuple[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    storage: str,
    waits: bool,
) -> None:
    """The JVM worker runs on Linux alone. With uploads off, Loom Lite elsewhere never gives
    Java its first run, so the watch is delivered. On a server a workers pod may run Linux."""
    from server.code.app.index import compiler_tier, tier_health
    from server.settings import LITE_DEFAULTS, settings

    _, (_, b, _) = history
    monkeypatch.setattr(settings, "storage", storage)
    for name, value in LITE_DEFAULTS.items():
        if name.startswith("code_scip_") and name.endswith("_enabled"):
            monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(settings, "code_scip_apply_enabled", False)
    monkeypatch.setattr(settings, "code_scip_jvm_delta_enabled", True)
    monkeypatch.setattr(compiler_tier, "sys", SimpleNamespace(platform=platform), raising=False)
    fake.tree = {"pom.xml"}
    fake.state = {"git_head": {"value": b}, "scip_commit": {"value": b}}

    out = await h.handle_code_coverage_watch(_watch(b))
    assert out.commit_coverage is not None
    assert out.commit_coverage.waiting_on == (["Java / Kotlin / Scala"] if waits else [])
    assert (out.ready, len(fake.events)) == (not waits, 0 if waits else 1)
    assert ("jvm" in tier_health.unfed_producers()) is not waits


@pytest.mark.asyncio
async def test_a_watch_a_previous_build_delivered_before_a_first_run_stays_delivered(
    fake: Fake, history: tuple[str, list[str]]
) -> None:
    """The fast and C++ tiers reach B and B's tree calls for Go, which has not run. A
    previous build's notifier ignores Go's unset watermark and delivers the watch on B
    through `deliver`, which both builds share. This build still waits on Go in its answer,
    posts no second event and keeps the delivery, also once Go reaches B."""
    _, (_, b, _) = history
    fake.tree = {"CMakeLists.txt", "go.mod"}
    fake.state = {"git_head": {"value": b}, "scip_commit": {"value": b}}
    watch = svc.new_watch(ORG, NS, b, INBOX, "bot")
    await wrepo.insert_watch_version(watch)
    earlier = {"tiers": [{"producer": "clang", "label": "C++", "watermark": b}]}
    emitted, _ = await svc.deliver(watch, earlier)
    assert emitted and len(fake.events) == 1

    out = await h.handle_code_coverage_watch(_watch(b))
    assert not out.ready and not out.emitted and out.delivered_at is not None
    assert out.commit_coverage is not None and out.commit_coverage.waiting_on == ["Go"]
    assert (await svc.notify_once()).emitted == 0

    fake.state["scip_commit_go"] = {"value": b}
    assert (await svc.notify_once()).emitted == 0 and len(fake.events) == 1


class PgWatches:
    """Postgres's loom.code_coverage_watches: one row a key, whose undelivered watch starts
    its 30 days again at each watch, deleted by unwatch, marked delivered once."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str, str], CoverageWatch] = {}
        self.expired = 0

    async def watch(self, org, ns, sha, inbox, created_by):
        key = (org, ns, sha, inbox)
        now = datetime.now(UTC).replace(tzinfo=None)
        row = self.rows.get(key)
        if row is None:
            row = CoverageWatch(org, ns, sha, inbox, created_by, now, None, 0, 0)
        elif row.delivered_at is None:
            row = dataclasses.replace(row, created_at=now)
        self.rows[key] = row
        return row

    async def unwatch(self, org, ns, sha, inbox):
        return self.rows.pop((org, ns, sha, inbox), None) is not None

    async def mark_delivered(self, watch):
        key = pg_watches.key_of(watch)
        row = self.rows.get(key)
        if row is None or row.delivered_at is not None:
            return None
        at = datetime.now(UTC).replace(tzinfo=None)
        self.rows[key] = dataclasses.replace(row, delivered_at=at)
        return at

    async def pending(self, after, *, limit, refused):
        keys = sorted(
            k
            for k, r in self.rows.items()
            if r.delivered_at is None
            and k[0] not in refused
            and (after is None or k > tuple(after))
        )
        return [self.rows[k] for k in keys[:limit]]

    async def expire(self):
        self.expired += 1
        return 0


@pytest.fixture()
def pg_fake(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> PgWatches:
    """The Postgres authority: the watches are Postgres's, and no statement reaches the
    ClickHouse watch table."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(svc, "_walked_to", None)
    p = PgWatches()
    for name in ("watch", "unwatch", "mark_delivered", "pending", "expire"):
        monkeypatch.setattr(pg_watches, name, getattr(p, name))

    async def clickhouse_watch_table(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the ClickHouse watch table was used under Postgres")

    for name in ("fetch_watch", "pending_watches", "insert_watch_version"):
        monkeypatch.setattr(wrepo, name, clickhouse_watch_table)
    return p


@pytest.mark.asyncio
async def test_under_postgres_a_watch_is_delivered_from_postgres_once(
    fake: Fake, pg_fake: PgWatches, history: tuple[str, list[str]]
) -> None:
    _, (a, b, c) = history
    fake.set_heads(fast=c, clang=a)
    out = await h.handle_code_coverage_watch(_watch(b))
    again = await h.handle_code_coverage_watch(_watch(b))
    assert not out.ready and out.delivered_at is None and again.delivered_at is None
    assert list(pg_fake.rows) == [(ORG, NS, b, INBOX)]

    got = await code_coverage_notify.run_pass()
    assert (got.pending, got.delivered, got.emitted) == (1, 0, 0) and not fake.events

    fake.set_heads(fast=c, clang=b)
    got = await code_coverage_notify.run_pass()
    assert (got.delivered, got.emitted) == (1, 1) and len(fake.events) == 1
    delivered_at = pg_fake.rows[(ORG, NS, b, INBOX)].delivered_at
    assert delivered_at is not None

    # A delivery racing the pass finds the row marked: the mark stays the first.
    watch = pg_fake.rows[(ORG, NS, b, INBOX)]
    posted, _ = await svc.deliver(dataclasses.replace(watch, delivered_at=None), {"tiers": []})
    assert not posted and len(fake.events) == 1
    assert pg_fake.rows[(ORG, NS, b, INBOX)].delivered_at == delivered_at

    got = await code_coverage_notify.run_pass()
    assert got.pending == 0 and pg_fake.expired == 3  # each pass deletes what is past its time


@pytest.mark.asyncio
async def test_under_postgres_the_walk_reaches_watches_behind_a_page_never_covered(
    fake: Fake, pg_fake: PgWatches, history: tuple[str, list[str]]
) -> None:
    """A page of two, both on a namespace no tier will cover: the next pass reads past
    them and delivers a later org's covered watch, then the walk starts again."""
    _, (a, _b, c) = history
    fake.set_heads(fast=c, clang=c)
    for sha in (a, c):
        await pg_fake.watch("a-org", "code-gone", sha, INBOX, "")
    await pg_fake.watch(ORG, NS, a, INBOX, "")

    first = await svc.notify_once(limit=2)
    second = await svc.notify_once(limit=2)
    third = await svc.notify_once(limit=2)

    assert (first.pending, first.unknown_namespace, first.delivered) == (2, 2, 0)
    assert (second.pending, second.delivered, second.emitted) == (1, 1, 1)
    assert (third.pending, third.unknown_namespace) == (2, 2)
    assert [e["task_id"] for e in fake.events] == [wrepo.event_id(ORG, NS, a, INBOX)]


@pytest.mark.asyncio
async def test_under_postgres_a_full_page_of_another_pods_watches_is_no_idle_pass(
    fake: Fake,
    pg_fake: PgWatches,
    history: tuple[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page of two, both of an org another workers pod delivers: the pass checks
    nothing yet is not idle, so the next one reads on at the interval and delivers this
    pod's watch; only the short page past it is idle."""
    from server.code.app.index import shards
    from server.workers import pass_context

    _, (a, _b, c) = history
    fake.set_heads(fast=c, clang=c)
    for sha in (a, c):
        await pg_fake.watch("a-org", NS, sha, INBOX, "")
    await pg_fake.watch(ORG, NS, a, INBOX, "")

    async def mine(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
        return [p for p in pairs if p[0] == ORG]

    monkeypatch.setattr(shards, "owned_namespaces", mine)
    monkeypatch.setattr(
        code_coverage_notify, "notify_once", functools.partial(svc.notify_once, limit=2)
    )
    passes: list[tuple[int, int, bool]] = []
    for _ in range(4):
        ctx = pass_context.begin("code_coverage_notify")
        try:
            got = await code_coverage_notify.run_pass()
        finally:
            pass_context.clear()
        passes.append((got.pending, got.delivered, ctx.idle))

    assert passes == [(0, 0, False), (1, 1, False), (0, 0, False), (0, 0, True)]
    assert [e["task_id"] for e in fake.events] == [wrepo.event_id(ORG, NS, a, INBOX)]


@pytest.mark.asyncio
async def test_under_postgres_a_pass_that_fails_reads_its_page_again(
    fake: Fake,
    pg_fake: PgWatches,
    history: tuple[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The walk moves past a page only once a pass handled it: a state read that fails
    leaves the next pass on the same page, not past it."""
    from server.code.store import index as code_repo

    _, (a, _b, c) = history
    fake.set_heads(fast=c, clang=c)
    for sha in (a, c):
        await pg_fake.watch(ORG, NS, sha, INBOX, "")
    await pg_fake.watch("z-org", NS, a, INBOX, "")  # past the first page
    stub = code_repo.CodeRepo
    read = stub.all_state_many
    calls: list[Any] = []

    async def down_once(self: Any, pairs: Any) -> Any:
        calls.append(pairs)
        if len(calls) == 1:
            raise ConnectionError("ClickHouse did not answer")
        return await read(self, pairs)

    monkeypatch.setattr(stub, "all_state_many", down_once)
    with pytest.raises(ConnectionError):
        await svc.notify_once(limit=2)
    got = await svc.notify_once(limit=2)

    assert (got.pending, got.delivered, got.emitted) == (2, 2, 2)


@pytest.mark.asyncio
async def test_under_postgres_a_pass_cut_by_its_deadline_goes_on_past_the_cut(
    fake: Fake,
    pg_fake: PgWatches,
    history: tuple[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A watch whose check outlasts every pass's deadline: the pass cut on it moves
    past it, so the next pass reaches the watch after it, and the lap after that checks
    the slow watch again."""
    _, shas = history
    first, slow, last = sorted(shas)
    for sha in shas:
        await pg_fake.watch(ORG, NS, sha, INBOX, "")
    checked: list[str] = []

    async def check(cfg: Any, sha: str, state: Any, runs: Any) -> dict[str, Any]:
        checked.append(sha)
        if sha == slow:
            await asyncio.Event().wait()  # outlasts the pass's deadline
        return {"ready": False}

    monkeypatch.setattr(svc, "coverage_for", check)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.5):  # how the supervisor cuts a pass
            await svc.notify_once()
    async with asyncio.timeout(5):
        after = await svc.notify_once()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.5):
            await svc.notify_once()

    assert after.pending == 1
    assert checked == [first, slow, last, first, slow]


@pytest.mark.asyncio
async def test_under_postgres_unwatch_deletes_the_row(
    fake: Fake, pg_fake: PgWatches, history: tuple[str, list[str]]
) -> None:
    _, (a, _b, c) = history
    fake.set_heads(fast=a, clang=a)
    await h.handle_code_coverage_watch(_watch(c))
    args = {"org": ORG, "namespace": NS, "commit": c, "inbox": INBOX}
    out = await h.handle_code_coverage_unwatch(ops.CodeCoverageUnwatchInput(**args))
    assert out.removed and not pg_fake.rows
    out = await h.handle_code_coverage_unwatch(ops.CodeCoverageUnwatchInput(**args))
    assert not out.removed


@pytest.mark.asyncio
async def test_the_clickhouse_authority_sends_no_postgres_statement(
    fake: Fake, history: tuple[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def postgres(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a Postgres statement under the ClickHouse authority")

    for name in ("watch", "unwatch", "mark_delivered", "pending", "expire"):
        monkeypatch.setattr(pg_watches, name, postgres)
    _, (a, b, c) = history
    fake.set_heads(fast=c, clang=a)
    await h.handle_code_coverage_watch(_watch(b))
    fake.set_heads(fast=c, clang=c)
    got = await code_coverage_notify.run_pass()
    assert (got.delivered, got.emitted, got.expired) == (1, 1, 0)
    args = {"org": ORG, "namespace": NS, "commit": b, "inbox": INBOX}
    assert (await h.handle_code_coverage_unwatch(ops.CodeCoverageUnwatchInput(**args))).removed
