"""A repository of a tracker feed record that follows the retention of the knowledge table
source reading its documents, against a real ClickHouse. A sync retires the items past
the source's retention from the record, leaving content-free tombstones the table source
reads as gone, and keeps an issue whose copy a legal hold keeps. The source's next turn
then removes the tombstoned copies with the mechanism `retention`, through the removal
funnel every source shares, whose purge takes a removed copy's link and facet rows with
it (`tests/integration/test_document_purge.py`: `test_a_removed_document_leaves_every_table`
and `test_a_removed_document_takes_its_rests_on_edges_and_decision_marks`). A repository
with no cursor reads nothing from before the source's first-run window, and a source of
another organization cannot be followed.

The record is the feed's own database (`test_github_feed.py`'s `feed_record`), the
upstream provider is a fake, and the sync runs in-process against the deployment's
source registry, controls, holds and audit log. The first test reaches the source's
turns through a running server, as the worker would; the table reader's reading of a
row marked deleted as gone is `test_service_worker_turn.py`'s."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org
from tests.integration.test_assigned_source_retention import (
    _claim,
    _commit,
    _live,
    _put,
    _removals,
)
from tests.integration.test_github_feed import feed_record as feed_record
from tests.integration.test_legal_hold_deferral import _seed_hold
from tests.integration.test_source_worker_turn_ch import (
    DIGEST,
    HOME,
    HOST,
    WORKER,
    _assign_notes,
)

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs(
        "creates ClickHouse users or settings profiles; chDB runs every statement as its one user"
    ),
]

REPO = "acme/widgets"
NAME = "tracker"
RETENTION = 365
# The days before now each issue was last updated: two past retention, one past it whose
# copy a legal hold keeps, and one inside it.
ISSUES = {1: 1000, 2: 700, 3: 400, 4: 30}
HELD = 3
PULL, PULL_DAYS = 5, 500


def _ago(days: float) -> str:
    return (datetime.now(UTC).replace(microsecond=0) - timedelta(days=days)).isoformat()


def _comment(ident: int, number: int, days: float, *, review: bool = False) -> dict[str, Any]:
    """A comment on item `number` as the provider lists it."""
    kind = "pulls" if review else "issues"
    return {
        "id": ident,
        ("pull_request_url" if review else "issue_url"): (
            f"https://api.github.com/repos/{REPO}/{kind}/{number}"
        ),
        "body": f"reply {ident}",
        "user": {"login": "octo"},
        "created_at": _ago(days),
        "updated_at": _ago(days),
    }


async def _configured(f: Any, org: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The record of the current version, holding REPO with a sealed token, and a writer
    granted `ALTER DELETE` on it."""
    from server.cli.tracker_feed import _validate_writer
    from server.tracker.app import github_feed as feed

    await f.deployment.execute(f"GRANT ALTER DELETE ON `{f.database}`.* TO `{f.params['writer']}`")
    assert await _validate_writer(f.record, f.database) is True
    await feed.initialize(f.record, org, f.owner)
    metadata = AsyncMock(return_value=dict(id=7, full_name=REPO, private=False))
    monkeypatch.setattr(feed.provider, "metadata", metadata)
    await feed.configure(
        f.record,
        org=org,
        owner_uuid=f.owner,
        repo=REPO,
        token="read-only-fixture",
        allowed_repos={REPO},
        provider_name="github",
        open_repos=set(),
    )


def _options(f: Any, org: str) -> dict[str, Any]:
    return dict(org=org, owner_uuid=f.owner, repo=REPO, allowed_repos={REPO})


async def _numbers(f: Any, sql: str) -> list[int]:
    return [int(row["n"]) for row in await f.record.query_all(sql)]


@pytest.mark.asyncio
async def test_a_bound_sync_retires_the_record_and_the_source_removes_the_copies_by_retention(
    feed_record: Any,
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a sync of a repository bound to a table source with retention 365 leaves
    an issue, pull request or comment last updated before the cut-off in the record, keeps
    content in such an issue's document or serves it through the record's issue view;
    when it retires an issue whose copy a legal hold keeps, or one inside retention; or
    when the source's turn that reads the tombstones as gone removes their copies under
    another mechanism than `retention`, or removes a held or recent copy."""
    from server.knowledge.domain.source_controls import Controls
    from server.knowledge.store import source_controls as controls_store
    from server.knowledge.store import sources as sources_store
    from server.tracker.app import github_feed as feed
    from server.tracker.domain import github_feed as domain
    from server.tracker.store import github_feed as store

    f, base = feed_record, control_plane_url
    org = worker_source_org(f.org)
    _assign_notes(
        base,
        mint_test_token,
        ch_client,
        org,
        WORKER,
        HOME,
        name=NAME,
        reader="table",
        ref="feed-documents",
        selection="listed",
        items=[{"id": REPO}],
    )
    await _configured(f, org, monkeypatch)

    # Three years of the repository: the issues of ISSUES, a pull request past retention
    # with a review comment, and a comment on each issue as old as it.
    issues = [
        domain.item_row(
            REPO,
            dict(number=n, title=f"Issue {n}", created_at=_ago(days), updated_at=_ago(days)),
            is_pr=False,
        )
        for n, days in ISSUES.items()
    ]
    pull = domain.item_row(
        REPO,
        dict(number=PULL, title="Change", created_at=_ago(PULL_DAYS), updated_at=_ago(PULL_DAYS)),
        is_pr=True,
    )
    comments = [
        domain.comment_row(REPO, _comment(10 * n, n, days), review=False)
        for n, days in ISSUES.items()
    ]
    review = _comment(50, PULL, PULL_DAYS, review=True)
    comments.append(domain.comment_row(REPO, review, review=True))
    identity = feed.identity(org)
    await store.put_items(f.record, "feed_issues", issues, identity, REPO)
    await store.put_items(f.record, "feed_prs", [pull], identity, REPO)
    await store.put_items(f.record, "feed_comments", comments, identity, REPO)
    await feed._compose(
        f.record,
        feed._PROVIDERS["github"],
        identity | {"repository": REPO},
        list(ISSUES),
        private=False,
        observed=datetime.now(UTC),
        ignored=domain.Filters(),
    )

    # The source's turn copies each document, dated as the profile's `date` maps it.
    worker = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject=WORKER)
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    claim = _claim(base, worker, org, NAME, reader="table", profile=DIGEST)
    copies = {
        n: _put(base, worker, org, NAME, claim, f"{REPO}#{n}", days)["source_uri"]
        for n, days in ISSUES.items()
    }
    _commit(base, worker, org, NAME, claim)
    _seed_hold(ch_client, org, HOME, 1, ("document", copies[HELD]))
    src = await sources_store.get_source(org, HOME, NAME)
    assert src is not None
    version = await controls_store.controls_next_version(org, HOME, NAME)
    controls = Controls(src.source_id, RETENTION, "all")
    await controls_store.insert_controls(
        [controls_store.controls_row(src, controls, "", actor=HOST, version=version)]
    )

    followed = await feed.follow(
        f.record, **_options(f, org), namespace=HOME, name=NAME, deletes=True
    )
    assert followed == {"repository": REPO, "follows": f"{HOME}/{NAME}"}
    monkeypatch.setattr(
        feed.provider, "pages", AsyncMock(return_value=feed.provider.Batch([], True))
    )
    said: list[str] = []
    counts = await feed.sync(f.record, **_options(f, org), say=said.append, deletes=True)
    assert counts["retired"] == 3 and said == ["retired 3 items past retention"]

    issues_sql = "SELECT toUInt64(number) AS n FROM feed_issues FINAL ORDER BY n"
    assert await _numbers(f, issues_sql) == [HELD, 4]
    assert await _numbers(f, "SELECT toUInt64(number) AS n FROM feed_prs FINAL") == []
    comments_sql = "SELECT toUInt64(item_number) AS n FROM feed_comments FINAL ORDER BY n"
    assert await _numbers(f, comments_sql) == [HELD, 4]
    served = "SELECT toUInt64(number) AS n FROM github_issues ORDER BY n"
    assert await _numbers(f, served) == [HELD, 4]
    documents = {
        row["item_id"]: row
        for row in await f.record.query_all("SELECT item_id, title, body, deleted FROM documents")
    }
    for n in ISSUES:
        retired = n not in (HELD, 4)
        row = documents[f"{REPO}#{n}"]
        assert row["deleted"] == int(retired), n
        assert (row["title"] == "" and row["body"] == "") is retired, n
    audited = ch_client.query(
        "SELECT namespace, subject FROM loom.audit_log WHERE org = {org:String} "
        "AND event_type = 'tracker.feed.retired'",
        parameters={"org": org},
    ).result_rows
    ((namespace, subject),) = audited
    assert namespace == HOME
    recorded = json.loads(subject)
    assert recorded.pop("cutoff").endswith("Z")
    assert recorded == {"source": NAME, "repository": REPO, "items": 3, "mechanism": "retention"}

    # The source's next turn reads the tombstones as gone.
    gone = tuple(sorted(item_id for item_id, row in documents.items() if row["deleted"]))
    assert gone == (f"{REPO}#1", f"{REPO}#2")
    claim = _claim(base, worker, org, NAME, reader="table", profile=DIGEST)
    _commit(base, worker, org, NAME, claim, gone=gone)

    async def both() -> dict[str, tuple[str, str]]:
        found = await _removals(org)
        return found if {copies[1], copies[2]} <= set(found) else {}

    found = await eventually(both, description="both tombstoned copies removed")
    assert found[copies[1]] == found[copies[2]] == ("retention", "retention")
    assert _live(base, host, org, copies[HELD]) and _live(base, host, org, copies[4])


@pytest.mark.asyncio
async def test_a_new_repository_reads_from_the_window_and_follows_only_its_own_org(
    feed_record: Any, worker_source_org: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the first sync of a repository bound to a source with a first-run window
    of 730 days asks the provider for anything older, or stores an item or comment the
    provider answers from before the window; when it retires anything without a
    retention; or when a source of another organization can be followed."""
    from server.core.datetimes import as_aware_utc
    from server.knowledge.domain.assigned_source import (
        AssignedItem,
        AssignedSourceConfig,
        encode_assigned_source,
    )
    from server.knowledge.domain.source_controls import Controls
    from server.knowledge.domain.sources import NAMESPACE_ACCESS
    from server.knowledge.store import source_controls as controls_store
    from server.knowledge.store import sources as sources_store
    from server.tracker.app import github_feed as feed

    f = feed_record
    org = worker_source_org(f.org)
    other = worker_source_org(unique_org("feed-other"))
    domain = feed.domain
    config = AssignedSourceConfig(
        version=1,
        reader="table",
        ref="feed-documents",
        generation=1,
        profile_digest=DIGEST,
        selection="listed",
        changed_since=True,
        max_documents=100,
        paused=False,
    )
    # The record's organization holds the source NAME; another holds "elsewhere".
    for owner, name in ((org, NAME), (other, "elsewhere")):
        await sources_store.insert_assigned_source(
            encode_assigned_source(
                org=owner,
                namespace=HOME,
                name=name,
                source_id=str(uuid.uuid4()),
                worker_subject=WORKER,
                registrant=HOST,
                access=NAMESPACE_ACCESS,
                config=config,
                items=(AssignedItem(id=REPO),),
            )
        )
    src = await sources_store.get_source(org, HOME, NAME)
    assert src is not None and src.created_at is not None
    version = await controls_store.controls_next_version(org, HOME, NAME)
    controls = Controls(src.source_id, backfill_days=730)
    await controls_store.insert_controls(
        [controls_store.controls_row(src, controls, "", actor=HOST, version=version)]
    )
    await _configured(f, org, monkeypatch)

    # Another organization's source is not found from the record's organization.
    with pytest.raises(domain.FeedInputError, match="must be a table source"):
        await feed.follow(
            f.record, **_options(f, org), namespace=HOME, name="elsewhere", deletes=True
        )
    await feed.follow(f.record, **_options(f, org), namespace=HOME, name=NAME, deletes=True)

    asked: dict[str, datetime | None] = {}
    raw = [
        {"number": n, "title": f"Issue {n}", "created_at": _ago(d), "updated_at": _ago(d)}
        for n, d in ((1, 1100), (2, 400), (3, 10))
    ]
    pages = {"items": raw, "comments": [_comment(10, 1, 1100), _comment(30, 3, 10)]}

    async def listed(repo: str, token: str, stream: str, since: Any, *, max_pages: int) -> Any:
        asked[stream] = since
        return feed.provider.Batch(pages.get(stream, []), True)

    monkeypatch.setattr(feed.provider, "pages", listed)
    counts = await feed.sync(f.record, **_options(f, org), deletes=True)
    assert counts["retired"] == 0
    floor = as_aware_utc(src.created_at) - timedelta(days=730)
    assert set(asked.values()) == {floor}
    issues_sql = "SELECT toUInt64(number) AS n FROM feed_issues FINAL ORDER BY n"
    assert await _numbers(f, issues_sql) == [2, 3]
    comments_sql = "SELECT toUInt64(comment_id) AS n FROM feed_comments FINAL ORDER BY n"
    assert await _numbers(f, comments_sql) == [30]
