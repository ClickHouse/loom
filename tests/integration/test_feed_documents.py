"""The feed writes one whole document per issue into its record, and the view serves it."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from tests.integration.test_github_feed import feed_record as feed_record

pytestmark = pytest.mark.usefixtures("ch_target_required")

REPO = "widgets/repo"


def _aware(row):
    return {
        key: value.replace(tzinfo=UTC)
        if isinstance(value, datetime) and value.tzinfo is None
        else value
        for key, value in row.items()
    }


async def test_initialize_and_a_sync_write_documents_the_view_serves(feed_record, monkeypatch):
    from clickhouse_connect.driver.exceptions import DatabaseError

    from server.core.lease_writes import FenceUnavailableError, fenced
    from server.tracker.app import github_feed as feed
    from server.tracker.domain import github_feed as domain
    from server.tracker.store import github_feed as store

    f = feed_record
    await feed.initialize(f.record, f.org, f.owner)
    assert (await store.owner(f.record))["schema_version"] == feed.SCHEMA_VERSION == 4
    await f.deployment.execute(
        f"GRANT SELECT ON `{f.database}`.`documents` TO `{f.params['reader']}`"
    )
    await f.readonly.connect()

    now = datetime.now(UTC).replace(microsecond=0)
    stamp = now.isoformat()
    # Past the tracker view's bounds: 32,768 body characters, 64 comments of 2,048.
    body = "whole body " + "b" * 40_000 + " body end"
    issue = dict(
        number=1,
        title="Saved",
        body=body,
        labels=[{"name": "bug"}, {"name": "ui"}],
        user={"login": "author"},
        created_at=stamp,
        updated_at=stamp,
    )
    pull = dict(number=2, title="Change", body="pull body", created_at=stamp, updated_at=stamp)
    replies = [
        dict(
            id=n,
            issue_url=f"https://api.github.com/repos/{REPO}/issues/1",
            body=f"reply-{n:03d} " + "c" * 2_500,
            user={"login": f"user-{n}"},
            created_at=(now + timedelta(seconds=n)).isoformat(),
            updated_at=(now + timedelta(seconds=n)).isoformat(),
        )
        for n in range(1, 71)
    ]
    on_pull = dict(
        id=100,
        issue_url=f"https://api.github.com/repos/{REPO}/issues/2",
        body="said on the pull request",
        created_at=stamp,
        updated_at=stamp,
    )
    review = dict(
        id=200,
        pull_request_url=f"https://api.github.com/repos/{REPO}/pulls/2",
        body="inline review",
        created_at=stamp,
        updated_at=stamp,
    )
    batches = {
        "items": [issue, pull | {"pull_request": {}}],
        "comments": [*replies, on_pull],
        "review_comments": [review],
    }

    async def pages(repo, token, stream, since, **kwargs):
        return feed.provider.Batch(batches[stream], True)

    metadata = AsyncMock(return_value=dict(id=7, full_name=REPO, private=False))
    monkeypatch.setattr(feed.provider, "metadata", metadata)
    monkeypatch.setattr(feed.provider, "pages", pages)
    monkeypatch.setattr(feed.provider, "pull_request", AsyncMock(return_value=pull))
    monkeypatch.setattr(feed.store, "clock", AsyncMock(return_value=now))
    options = dict(org=f.org, owner_uuid=f.owner, repo=REPO, allowed_repos={REPO})
    await feed.configure(
        f.record, **options, token="read-only-fixture", provider_name="github", open_repos=set()
    )
    assert await feed.sync(f.record, **options) == dict(items=2, comments=71, review_comments=1)

    # The stored row, field by field: one issue, no pull request and no comment of one.
    issues, comments = await store.document_sources(f.record, f.org, REPO, [1, 2])
    assert [row["number"] for row in issues] == [1] and len(comments) == 70
    assert {comment["item_number"] for comment in comments} == {1}
    expected = (
        feed.identity(f.org)
        | {"repository": REPO}
        | domain.document_row(issues[0], comments, private=False, observed=now)
    )
    stored = await f.record.query_all("SELECT * EXCEPT version FROM feed_documents FINAL")
    assert [_aware(row) for row in stored] == [expected]
    text = expected["body"]
    assert text.startswith("Saved\nState: open. Labels: bug, ui.\n\n" + body + "\n\n")
    assert all(reply["body"] in text for reply in replies) and text.count("commented at") == 70
    assert text.index(replies[0]["body"]) < text.index(replies[69]["body"])
    assert "said on the pull request" not in text and "inline review" not in text
    assert expected["comments_omitted"] == 0

    # The view, as the reader's credential reads it.
    view = "SELECT * FROM documents"
    served = [_aware(row) for row in await f.readonly.query_all(view)]
    repository = _aware(await store.repository(f.record, f.org, REPO))
    version = await f.record.query_one("SELECT version FROM feed_documents FINAL")
    assert served == [
        dict(
            item_id=f"{REPO}#1",
            repository=REPO,
            title="Saved",
            body=text,
            link=f"https://github.com/{REPO}/issues/1",
            tags=["bug", "ui", "state:open"],
            created_at=now,
            updated_at=now + timedelta(seconds=70),
            changed_at=version["version"].replace(tzinfo=UTC),
            content_sha256=hashlib.sha256(text.encode()).hexdigest(),
            is_private=0,
            deleted=0,
            fresh_until=repository["visible_until"],
        )
    ]
    assert repository["visible_until"] == now + timedelta(seconds=feed.VISIBILITY_TTL_S)
    with pytest.raises(DatabaseError, match="ACCESS_DENIED|Not enough privileges"):
        await f.readonly.query_one("SELECT body FROM feed_documents LIMIT 1")

    # A rebuild composes the same text again under a later version.
    report = await feed.documents(f.record, **options, rebuild=True)
    assert report == {
        "repositories": {REPO: {"documents": 1, "rebuild_cursor": None}},
        "schema_version": 4,
    }
    rebuilt = [_aware(row) for row in await f.readonly.query_all(view)]
    assert rebuilt[0]["changed_at"] > served[0]["changed_at"]
    assert rebuilt == [served[0] | {"changed_at": rebuilt[0]["changed_at"]}]
    # The rebuild kept the row's revision: a turn fetched before it still publishes.
    assert (await store.repository(f.record, f.org, REPO))["revision"] == repository["revision"]

    # While another writer holds the record's lease, as a rebuild batch does, a turn is
    # refused before it writes and the next one succeeds.
    async with fenced(feed._key(await store.database_uuid(f.record))):
        with pytest.raises(FenceUnavailableError):
            await feed.sync(f.record, **options)
        with pytest.raises(FenceUnavailableError):
            await feed.documents(f.record, **options, rebuild=True)
    unmoved = [_aware(row) for row in await f.readonly.query_all(view)]
    assert unmoved == rebuilt
    assert await feed.sync(f.record, **options) == dict(items=2, comments=71, review_comments=1)

    # A private observation marks the row, whichever issue the turn wrote.
    later = now + timedelta(minutes=1)
    metadata.return_value = dict(id=7, full_name=REPO, private=True)
    monkeypatch.setattr(feed.store, "clock", AsyncMock(return_value=later))
    batches.update(items=[], comments=[], review_comments=[])
    assert await feed.sync(f.record, **options) == dict(items=0, comments=0, review_comments=0)
    private = [_aware(row) for row in await f.readonly.query_all(view)]
    assert private[0]["is_private"] == 1 and private[0]["changed_at"] > rebuilt[0]["changed_at"]
    assert private[0]["body"] == text
    marked = await f.record.query_one(
        "SELECT is_private, visibility_checked_at FROM feed_documents FINAL"
    )
    assert _aware(marked) == dict(is_private=1, visibility_checked_at=later)
