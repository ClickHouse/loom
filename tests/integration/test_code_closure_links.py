"""Which merged changes close an issue, from links, against a ClickHouse server, with the
handlers and the PR history worker's writes in this process.

`acme/widgets` is registered under a fresh org with its code namespace, which holds no
knowledge source, so no extractor version serves strong links there. The worker's rows
for change 7 ("Closes #12"), change 8 ("Adds a test fixture #12") and change 9 ("Fixes
other/repo#12") go in with their closing links, as a sync writes them: `code.history` for
issue 12 lists change 7 alone. A row a previous build wrote (the column set, no link) is
missing until one catch-up pass derives it. A `github` source in `eng` over the same
repository states a strong `fixes` link from change 11 to issue 12: a caller who reads
`eng` gets change 11 too, and one who reads the code namespace alone does not. A source's
extractor row in the code namespace is a lead and closes nothing. A `github` source in the
code namespace itself derives its change documents beside the closing links, and neither
writer's records or rows meet the other's.

A defect these fail on: closure read from the column or from a reference inside a
sentence or into another repository; a catch-up that misses a row written without links;
a source's link served to a caller who cannot read the item that states it, or an
extractor's row served strong; a closing link or record owned at the change document's
address. Skips without LOOM_CH_HOST. Every repository, issue and change is made up here."""

from __future__ import annotations

import dataclasses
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


async def _written_by_an_older_build(entry: Any, change: Any) -> None:
    """The ledger row of `change` as a previous build writes it: the column set, no link
    and no record."""
    from server.code.store.index import CodeRepo
    from server.code.store.index.rows import pr_history_row

    await CodeRepo().insert_rows(
        "code_pr_history",
        [
            pr_history_row(
                org=entry.org,
                namespace=entry.namespace,
                pr_number=change.number,
                title=change.title,
                body_excerpt=change.body,
                author=change.author,
                files=change.files,
                merged_at=change.merged_at,
                merge_commit_sha=change.merge_commit_sha,
                linked=[ISSUE],
            )
        ],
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

    await _synced(widgets, _change(7, "Closes #12"))
    repo = CodeRepo()
    await _written_by_an_older_build(widgets, _change(10, "Fixes #12"))
    assert [n for n, _ in await _closers(widgets)] == [7]
    assert await closing.catch_up(widgets, repo) == 1
    assert [n for n, _ in await _closers(widgets)] == [7, 10]
    # nothing is behind: the next pass derives nothing
    assert await closing.catch_up(widgets, repo) == 0


async def _source_states_closure(
    ch_client: Any, org: str, change: int, *, namespace: str = ENG
) -> list[Any]:
    """A `github` source in `namespace` over the repository, whose sync stored change
    `change` and issue 12 with the change's closing fact: a strong `fixes` link owned by
    the change's document there. The writes its derive took, the change's first."""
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
            "namespace": namespace,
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
            namespace,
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
            namespace=namespace,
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
        writes.append(WriteContext(org, namespace, uri, "test", SYNC_WORKER_ACTOR, None, row))
    await item_links_write.on_wave(writes)
    return writes


async def test_a_sources_link_counts_for_a_caller_who_reads_its_item(
    widgets: Any, ch_client: Any
) -> None:
    await _synced(widgets, _change(7, "Closes #12"), _change(11, "Retries the export."))
    await _source_states_closure(ch_client, widgets.org, 11)
    assert [n for n, _ in await _closers(widgets, ENG)] == [7, 11]
    # a reader of the code namespace alone reads none of the source's links
    assert [n for n, _ in await _closers(widgets)] == [7]


def _states(ch_client: Any, org: str, ns: str, owner: str, changes: dict[int, str]) -> None:
    """The item `owner` in `ns` states a strong `fixes` link from each change of `changes`
    to issue 12, asserted as its asserter, in one insert."""
    from server.code.domain import pr_links
    from server.core.datetimes import naive_utc_now_ms
    from server.knowledge.domain.item_links import (
        Authority,
        Basis,
        ItemRef,
        LinkAssertion,
        Writer,
    )
    from server.knowledge.store.item_links import link_row

    writer = Writer(actor="worker:sync", source_class="derived")
    rows = [
        link_row(
            ItemRef(org, ns, owner, 1),
            LinkAssertion(
                "fixes",
                pr_links.change_address(REPO, change),
                pr_links.issue_address(REPO, ISSUE),
                Basis.STATED,
                Authority.STRONG,
                asserter,
            ),
            writer,
            asserted_at=naive_utc_now_ms(),
            version=version,
        )
        for version, (change, asserter) in enumerate(changes.items(), start=1)
    ]
    ch_client.insert(
        "loom.item_links", [list(r.values()) for r in rows], column_names=list(rows[0])
    )


async def test_an_extractors_row_in_the_code_namespace_is_a_lead(
    widgets: Any, ch_client: Any
) -> None:
    """No extractor version serves strong links in the code namespace. A document there
    states strong `fixes` links from change 11, by a field, and from change 13, by a
    source's extractor: a reader of the namespace gets change 11, and change 13 is served
    as a lead, which closes nothing. The code plane's own row for change 7 stands."""
    await _synced(
        widgets,
        _change(7, "Closes #12"),
        _change(11, "Retries the export."),
        _change(13, "Retries the upload."),
    )
    owner = "docs/triage.md"
    await document(widgets.org, widgets.namespace, owner, "Triage notes", title="Triage")
    _states(
        ch_client,
        widgets.org,
        widgets.namespace,
        owner,
        {11: "field:closes", 13: "extractor:repos/closing_references@1"},
    )
    assert [n for n, _ in await _closers(widgets)] == [7, 11]


def _records(ch_client: Any, org: str, ns: str) -> dict[str, tuple[str, int, str]]:
    """Every derivation record of `ns`: address -> (source name, version, digest)."""
    rows = ch_client.query(
        "SELECT source_uri, source_name, version, profile_digest"
        " FROM loom.item_derivations FINAL WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org, "ns": ns},
    ).result_rows
    return {str(uri): (str(name), int(v), str(digest)) for uri, name, v, digest in rows}


async def test_a_source_in_the_code_namespace_and_the_closing_links_own_apart(
    widgets: Any, ch_client: Any
) -> None:
    """A `github` source with pull requests in the code namespace itself derives change
    7's document. The catch-up of change 7's ledger row records only its `code:closing/`
    owner and leaves the source's records as they were, so the source's next sync derives
    no document again; a second catch-up writes no record; and when the source derives an
    edited change document, the code plane's own `fixes` row stays live."""
    from server.code.app import closing
    from server.code.domain import pr_links
    from server.code.store.index import CodeRepo
    from server.knowledge.app import item_links_write

    org, ns = widgets.org, widgets.namespace
    writes = await _source_states_closure(ch_client, org, 7, namespace=ns)
    sourced = _records(ch_client, org, ns)
    assert sourced and not any(uri.startswith(pr_links.OWNER_PREFIX) for uri in sourced)
    repo = CodeRepo()
    await _written_by_an_older_build(widgets, _change(7, "Closes #12"))
    assert await closing.catch_up(widgets, repo) == 1
    after = _records(ch_client, org, ns)
    owner = pr_links.owner_of(pr_links.change_address(REPO, 7))
    assert {uri: r[0] for uri, r in after.items() if uri not in sourced} == {
        owner: pr_links.CODE_SOURCE_KEY
    }
    assert {uri: after[uri] for uri in sourced} == sourced
    # the source's next sync finds its records current: no document is derived again
    await item_links_write.on_wave(writes)
    assert _records(ch_client, org, ns) == after
    assert await closing.catch_up(widgets, repo) == 0
    assert _records(ch_client, org, ns) == after
    # the source derives the change's edited document, which closes nothing now
    change = writes[0]
    assert change.row is not None
    text = "#7 Retry the export, edited"
    edited = change.row.model_copy(
        update={
            "content": text,
            "metadata": json.dumps({"source_kind": "github"}),
            "revision": 2,
            "content_sha256": f"sha:{change.source_uri}:2",
        }
    )
    await item_links_write.on_wave([dataclasses.replace(change, prior=change.row, row=edited)])
    rederived = _records(ch_client, org, ns)
    assert rederived[change.source_uri][1] > after[change.source_uri][1]
    assert rederived[owner] == after[owner]
    assert await closing.closing_changes(org, ns, [ISSUE]) == {ISSUE: [7]}
