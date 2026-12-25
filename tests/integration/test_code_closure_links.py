"""Which merged changes close an issue, from links, against a ClickHouse server, with the
handlers and the PR history worker's writes in this process.

`acme/widgets` is registered under a fresh org with its code namespace. The worker's
rows for change 7 ("Closes #12"), change 8 ("Adds a test fixture #12") and change 9
("Fixes other/repo#12") go in with their closing links, as a sync writes them: `code.history`
for issue 12 lists change 7 alone. A row a previous build wrote (the column set, no link)
is missing until one catch-up pass derives it. A `github` source in `eng` over the same
repository states a strong `fixes` link from change 11 to issue 12: a caller who reads
`eng` gets change 11 too, and one who reads the code namespace alone does not.

A defect these fail on: closure read from the column or from a reference inside a
sentence or into another repository; a catch-up that misses a row written without links;
a source's link served to a caller who cannot read the item that states it. Skips without
LOOM_CH_HOST. Every repository, issue and change is made up here."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._in_process import stores
from tests.integration._mirrored_copy import document
from tests.integration._resources import unique_org
from tests.integration._sources import put_source

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

REPO = "acme/widgets"
ENG = "eng"
ISSUE = 12


@pytest.fixture
async def widgets(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """`acme/widgets` registered under a fresh org with its code namespace, every live
    replica past the link gates (this process sends no heartbeat)."""
    from server.auth import machines
    from server.code.app import closing
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.knowledge.app import item_links_read, item_links_write, source_profile
    from server.settings import settings

    async def opened(*_: Any) -> bool:
        return True

    for module, name in (
        (item_links_write, "links_open"),
        (item_links_write, "may_hold_rows"),
        (item_links_read, "fleet_at_cached"),
        (closing, "fleet_at_cached"),
        (source_profile.machines, "fleet_state_cached"),
        (machines, "fleet_state"),
    ):
        monkeypatch.setattr(module, name, opened)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    org = unique_org("closure-links")
    entry = RepoConfig(
        org=org,
        namespace=f"code-widgets-{uuid.uuid4().hex[:6]}",
        repo=REPO,
        git_dir="",
        git_remote=f"https://github.com/{REPO}.git",
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([entry], frozenset())
    async with stores():
        yield entry
    set_registry_repos([], frozenset())


def _change(n: int, body: str) -> Any:
    from server.clients.github import MergedPR

    merged = datetime.now(UTC).replace(microsecond=0, tzinfo=None) - timedelta(hours=n)
    return MergedPR(
        number=n,
        title=f"Change {n}",
        author="dana",
        labels=[],
        merge_commit_sha=f"{n:040d}",
        merged_at=merged,
        updated_at=merged,
        files=["src/widgets.py"],
        body=body,
    )


async def _synced(entry: Any, *changes: Any) -> None:
    """The worker's rows for `changes`, and their closing links, as a sync writes them."""
    from server.code.app import closing
    from server.code.store.index import CodeRepo
    from server.code.workers.pr_history import pr_rows

    repo = CodeRepo()
    rows, bodies = await pr_rows(repo, entry.org, entry.namespace, list(changes), repository=REPO)
    await repo.insert_rows("code_pr_history", rows)
    await closing.record(entry, rows, bodies)


@contextmanager
def _reading(org: str, *namespaces: str) -> Iterator[None]:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    set_current_auth(
        AuthInfo(
            subject="reader@example.com",
            org=org,
            namespaces=namespaces,
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(None)


async def _closers(entry: Any, *namespaces: str) -> list[tuple[int, str]]:
    """The changes `code.history` lists for issue 12, as a reader of `namespaces`."""
    from server.code.api.models_history import CodeHistoryInput
    from server.code.app.symbol.history import handle_code_history

    with _reading(entry.org, entry.namespace, *namespaces):
        out = await handle_code_history(
            CodeHistoryInput(org=entry.org, namespace=entry.namespace, numbers=[ISSUE], limit=5)
        )
    return [(int(p["pr_number"]), str(p["role"])) for p in out.prs]


async def test_closure_comes_from_line_start_references_into_the_repository(
    widgets: Any,
) -> None:
    await _synced(
        widgets,
        _change(7, "Closes #12"),
        _change(8, "Adds a test fixture #12"),
        _change(9, "Fixes other/repo#12"),
    )
    assert await _closers(widgets) == [(7, f"fixes #{ISSUE}")]


async def test_a_row_written_without_links_is_derived_by_the_catch_up(widgets: Any) -> None:
    from server.code.app import closing
    from server.code.store.index import CodeRepo
    from server.code.store.index.rows import pr_history_row

    await _synced(widgets, _change(7, "Closes #12"))
    repo = CodeRepo()
    # as a previous build writes it: the column set, no link and no record
    earlier = _change(10, "Fixes #12")
    await repo.insert_rows(
        "code_pr_history",
        [
            pr_history_row(
                org=widgets.org,
                namespace=widgets.namespace,
                pr_number=10,
                title=earlier.title,
                body_excerpt=earlier.body,
                author=earlier.author,
                files=earlier.files,
                merged_at=earlier.merged_at,
                merge_commit_sha=earlier.merge_commit_sha,
                linked=[ISSUE],
            )
        ],
    )
    assert [n for n, _ in await _closers(widgets)] == [7]
    assert await closing.catch_up(widgets, repo) == 1
    assert [n for n, _ in await _closers(widgets)] == [7, 10]
    # nothing is behind: the next pass derives nothing
    assert await closing.catch_up(widgets, repo) == 0


async def _source_states_closure(ch_client: Any, org: str, change: int) -> None:
    """A `github` source in ENG over the repository, whose sync stored change `change` and
    issue 12 with the change's closing fact: a strong `fixes` link owned by the change's
    document in ENG."""
    from server.core.datetimes import naive_utc_now_ms
    from server.knowledge.app import item_links_write
    from server.knowledge.app.document_effects import WriteContext
    from server.knowledge.domain.kinds import github
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store.documents import DocumentRow

    put_source(
        ch_client,
        {
            "org": org,
            "namespace": ENG,
            "name": "repos",
            "source_id": str(uuid.uuid4()),
            "kind": "github",
            "config_json": "{}",
            "items_json": json.dumps(
                [{"type": "repository", "id": REPO, "owner": "acme", "name": "widgets"}]
            ),
            "credential_enc": "not-sealed",
            "created_by": "ana",
            "active": True,
        },
    )
    pull = github.pull_address(REPO, change)
    issue = github.address(REPO, ISSUE)
    writes = []
    for uri, title, facts in (
        (pull, f"#{change} Retry the export", {github.CLOSES_KEY: [issue]}),
        (issue, f"#{ISSUE} Exports time out", {}),
    ):
        metadata = {"source_kind": "github", **facts}
        await document(
            org,
            ENG,
            uri,
            title,
            title=title,
            tags=("source:repos",),
            actor=SYNC_WORKER_ACTOR,
            metadata=metadata,
            source_class="imported",
        )
        row = DocumentRow(
            org=org,
            namespace=ENG,
            source_uri=uri,
            doc_id=f"id:{uri}",
            title=title,
            content=title,
            tags=["source:repos"],
            metadata=json.dumps(metadata),
            version=1,
            ingested_at=naive_utc_now_ms(),
            actor=SYNC_WORKER_ACTOR,
            source_class="imported",
            revision=1,
            content_sha256=f"sha:{uri}:1",
            agent="sync",
            user_id="-",
            session_id="-",
        )
        writes.append(WriteContext(org, ENG, uri, "test", SYNC_WORKER_ACTOR, None, row))
    await item_links_write.on_wave(writes)


async def test_a_sources_link_counts_for_a_caller_who_reads_its_item(
    widgets: Any, ch_client: Any
) -> None:
    await _synced(widgets, _change(7, "Closes #12"), _change(11, "Retries the export."))
    await _source_states_closure(ch_client, widgets.org, 11)
    assert [n for n, _ in await _closers(widgets, ENG)] == [7, 11]
    # a reader of the code namespace alone reads none of the source's links
    assert [n for n, _ in await _closers(widgets)] == [7]
