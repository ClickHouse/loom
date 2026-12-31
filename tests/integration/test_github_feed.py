"""The owned record's views enforce current visibility and bounded comments."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.integration._resources import unique_org

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs(
        "creates ClickHouse users or settings profiles; chDB runs every statement as its one user"
    ),
]


@pytest.fixture
async def feed_record(monkeypatch):
    from server.cli.tracker_feed import _validate_writer
    from server.core.ch import ExternalCHClient, get_client, set_query_tag
    from server.settings import settings
    from server.tracker.store import github_feed as store

    set_query_tag("test.github_feed")
    org = unique_org("github-feed")
    suffix = uuid.uuid4().hex
    database, writer, reader = "feed_" + suffix, "fw_" + suffix, "fr_" + suffix
    password = uuid.uuid4().hex
    password_env = "LOOM_FEED_TEST_PASSWORD_" + suffix
    monkeypatch.setenv(password_env, password)
    digest = hashlib.sha256(password.encode()).hexdigest()
    deployment = get_client()
    await deployment.connect()
    params = dict(db=database, writer=writer, reader=reader)
    record = None
    readonly = None
    try:
        await deployment.execute("CREATE DATABASE {db:Identifier}", params)
        for user in (writer, reader):
            # Password syntax needs a literal; this locally generated digest is hex only.
            await deployment.execute(
                f"CREATE USER `{user}` IDENTIFIED WITH sha256_hash BY '{digest}'",
                {"user": user},
            )
        await deployment.execute(
            "GRANT CREATE TABLE, CREATE VIEW, DROP VIEW, ALTER ADD COLUMN, SELECT, INSERT"
            f" ON `{database}`.* TO `{writer}`",
            params,
        )
        for table in ("columns", "databases", "tables"):
            await deployment.execute(f"GRANT SELECT ON system.{table} TO `{writer}`")
        await deployment.execute(f"ALTER USER `{reader}` SETTINGS readonly = 2", params)
        await deployment.execute(f"GRANT SELECT ON system.columns TO `{reader}`", params)
        options = dict(
            host=settings.ch_host,
            port=settings.ch_port,
            secure=bool(settings.ch_secure),
            database=database,
            password=password,
        )
        record = ExternalCHClient(**options, username=writer)
        readonly = ExternalCHClient(**options, username=reader)
        await record.connect()
        await _validate_writer(record, database)
        yield SimpleNamespace(
            org=org,
            database=database,
            record=record,
            readonly=readonly,
            owner=await store.database_uuid(deployment),
            deployment=deployment,
            params=params,
            password_env=password_env,
        )
    finally:
        if readonly is not None:
            await readonly.disconnect()
        if record is not None:
            await record.disconnect()
        await deployment.execute("DROP DATABASE IF EXISTS {db:Identifier} SYNC", params)
        await deployment.execute(f"DROP USER IF EXISTS `{writer}`, `{reader}`", params)
        await deployment.disconnect()


async def test_feed_record_roundtrip_visibility_and_recent_comments(feed_record, monkeypatch):
    from server.tracker.app import github_feed as feed
    from server.tracker.domain import github_feed as domain
    from server.tracker.store import github_feed as store

    org, record, owner = feed_record.org, feed_record.record, feed_record.owner
    await feed.initialize(record, org, owner)
    await feed.initialize(record, org, owner)
    assert await store.owner_marker(record) == store.owner_tag(org, owner)
    monkeypatch.setattr(
        feed.provider,
        "metadata",
        AsyncMock(return_value=dict(id=7, full_name="widgets/repo", private=False)),
    )
    await feed.configure(
        record,
        org=org,
        owner_uuid=owner,
        repo="widgets/repo",
        token="read-only-fixture",
        allowed_repos={"widgets/repo"},
        provider_name="github",
        open_repos=set(),
    )
    now = datetime.now(UTC).replace(microsecond=0)
    item = domain.item_row(
        "widgets/repo",
        dict(
            number=1,
            title="Saved",
            body="Issue body",
            created_at=now.isoformat(),
            updated_at=now.isoformat(),
        ),
        is_pr=False,
    )
    await store.put_items(record, "feed_issues", [item], feed.identity(org), "widgets/repo")
    raw = await record.query_one("SELECT * EXCEPT version FROM feed_issues FINAL LIMIT 1")
    raw = {
        key: value.replace(tzinfo=UTC)
        if isinstance(value, datetime) and value.tzinfo is None
        else value
        for key, value in raw.items()
    }
    expected = feed.identity(org) | {"repository": "widgets/repo"} | item
    assert raw == expected
    comments = [
        domain.comment_row(
            "widgets/repo",
            dict(
                id=n,
                issue_url="https://api.github.com/repos/widgets/repo/issues/1",
                body=f"comment-{n:03d}",
                created_at=now.isoformat(),
                updated_at=(now + timedelta(seconds=n)).isoformat(),
            ),
            review=False,
        )
        for n in range(1, 66)
    ]
    await store.put_items(record, "feed_comments", comments, feed.identity(org), "widgets/repo")
    public = await record.query_one("SELECT id, body, is_private FROM github_issues LIMIT 1")
    assert public["is_private"] == 0
    assert "comment-065" in public["body"] and "comment-001" not in public["body"]
    assert public["body"].count("comment-") == 64
    row = await store.repository(record, org, "WIDGETS/REPO")
    assert row and feed.unseal(domain.SECRET_PURPOSE, row["token_enc"]) == "read-only-fixture"
    await feed._put(record, row | {"is_private": 1}, domain.SECRET_PURPOSE)
    private = await record.query_one("SELECT id, is_private FROM github_issues LIMIT 1")
    # no visibility enters an item's id: the item made private keeps it
    assert private["is_private"] == 1 and private["id"] == public["id"]
    await feed._put(
        record, row | {"visible_until": now - timedelta(seconds=1)}, domain.SECRET_PURPOSE
    )
    assert await record.query_one("SELECT count() AS n FROM github_issues") == {"n": 0}
    with pytest.raises(domain.FeedInputError, match="another deployment or organization"):
        await feed.initialize(record, org, str(uuid.uuid4()))


async def test_a_writer_granted_alter_delete_retires_record_rows(feed_record, monkeypatch):
    from server.cli.tracker_feed import _validate_writer
    from server.tracker.app import github_feed as feed
    from server.tracker.domain import github_feed as domain
    from server.tracker.store import github_feed as store

    f, repo = feed_record, "widgets/repo"
    assert await _validate_writer(f.record, f.database) is False
    await f.deployment.execute(f"GRANT ALTER DELETE ON `{f.database}`.* TO `{f.params['writer']}`")
    assert await _validate_writer(f.record, f.database) is True
    await feed.initialize(f.record, f.org, f.owner)
    monkeypatch.setattr(
        feed.provider, "metadata", AsyncMock(return_value=dict(id=7, full_name=repo, private=False))
    )
    await feed.configure(
        f.record,
        org=f.org,
        owner_uuid=f.owner,
        repo=repo,
        token="read-only-fixture",
        allowed_repos={repo},
        provider_name="github",
        open_repos=set(),
    )
    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    issues = [
        domain.item_row(
            repo, dict(number=n, title="Issue", created_at=stamp, updated_at=stamp), is_pr=False
        )
        for n in (1, 2)
    ]
    comment = domain.comment_row(
        repo,
        dict(
            id=1,
            issue_url=f"https://api.github.com/repos/{repo}/issues/1",
            body="reply",
            created_at=stamp,
            updated_at=stamp,
        ),
        review=False,
    )
    identity = feed.identity(f.org)
    await store.put_items(f.record, "feed_issues", issues, identity, repo)
    await store.put_items(f.record, "feed_comments", [comment], identity, repo)
    await feed._compose(
        f.record,
        feed._PROVIDERS["github"],
        identity | {"repository": repo},
        [1, 2],
        private=False,
        observed=datetime.now(UTC),
        ignored=domain.Filters(),
    )
    await store.tombstone_documents(f.record, f.org, repo, [1])
    await store.delete_items(f.record, f.org, repo, [1], [])
    numbers = "SELECT number FROM feed_issues FINAL ORDER BY number"
    assert [row["number"] for row in await f.record.query_all(numbers)] == [2]
    assert await f.record.query_all("SELECT comment_id FROM feed_comments FINAL") == []
    documents = await f.record.query_all(
        "SELECT item_id, title, body, deleted FROM documents ORDER BY item_id"
    )
    assert [(d["item_id"], d["title"], d["body"], d["deleted"]) for d in documents] == [
        (f"{repo}#1", "", "", 1),
        (f"{repo}#2", "Issue", documents[1]["body"], 0),
    ]
    # A plain read finds the tombstone alone: the earlier version and its text are gone.
    versions = await f.record.query_all(
        "SELECT title, deleted FROM feed_documents WHERE repository = {repo:String} AND number = 1",
        {"repo": repo},
    )
    assert versions == [{"title": "", "deleted": 1}]


async def test_feed_sync_replays_with_scoped_writer_and_readonly_views(feed_record, monkeypatch):
    from clickhouse_connect.driver.exceptions import DatabaseError

    from server.settings import settings
    from server.tracker.app import github_feed as feed
    from server.tracker.app.onboarding import probe_credential
    from server.tracker.domain.contract import diff
    from server.tracker.store import github_feed as store

    f = feed_record
    await feed.initialize(f.record, f.org, f.owner)
    for view in store.VIEWS:
        await f.deployment.execute(
            f"GRANT SELECT ON `{f.database}`.`{view}` TO `{f.params['reader']}`"
        )
    await f.readonly.connect()
    monkeypatch.setattr(settings, "tracker_self_service_allow_private_hosts", True)
    probe = await probe_credential(
        host=settings.ch_host,
        port=settings.ch_port,
        secure=bool(settings.ch_secure),
        database=f.database,
        user=f.params["reader"],
        password=os.environ[f.password_env],
    )
    assert probe.grants.read_only and not probe.unreadable
    report = diff("feed", f.database, probe.described)
    assert report.ok, report
    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    issue = dict(number=1, title="Issue", body="source issue", created_at=stamp, updated_at=stamp)
    pr = dict(number=2, title="PR", body="source pr", created_at=stamp, updated_at=stamp)
    comment = dict(
        id=1,
        issue_url="https://api.github.com/repos/widgets/repo/issues/1",
        body="issue reply",
        created_at=stamp,
        updated_at=stamp,
    )
    review = dict(
        id=2,
        pull_request_url="https://api.github.com/repos/widgets/repo/pulls/2",
        body="inline review",
        created_at=stamp,
        updated_at=stamp,
    )
    batches = {
        "items": [issue, pr | {"pull_request": {}}],
        "comments": [comment],
        "review_comments": [review],
    }

    async def pages(repo, token, stream, since, **kwargs):
        return feed.provider.Batch(batches[stream], True)

    monkeypatch.setattr(
        feed.provider,
        "metadata",
        AsyncMock(return_value=dict(id=7, full_name="widgets/repo", private=False)),
    )
    monkeypatch.setattr(feed.provider, "pages", pages)
    monkeypatch.setattr(feed.provider, "pull_request", AsyncMock(return_value=pr))
    options = dict(
        org=f.org, owner_uuid=f.owner, repo="widgets/repo", allowed_repos={"widgets/repo"}
    )
    await feed.configure(
        f.record, **options, token="read-only-fixture", provider_name="github", open_repos=set()
    )
    assert await feed.sync(f.record, **options) == dict(items=2, comments=1, review_comments=1)
    first = await store.repository(f.record, f.org, "widgets/repo")
    assert first and set(json.loads(first["cursors"])) == set(batches)
    assert await feed.sync(f.record, **options) == dict(items=2, comments=1, review_comments=1)
    replay = await store.repository(f.record, f.org, "widgets/repo")
    assert replay and replay["cursors"] == first["cursors"]
    assert (await f.readonly.query_one("SELECT body FROM github_issues LIMIT 1"))[
        "body"
    ] == "source issue\nissue reply"
    assert (
        "inline review"
        in (await f.readonly.query_one("SELECT body FROM github_prs LIMIT 1"))["body"]
    )
    assert await f.record.query_one("SELECT count() AS n FROM feed_comments FINAL") == {"n": 2}
    with pytest.raises(DatabaseError, match="ACCESS_DENIED|Not enough privileges"):
        await f.readonly.query_one("SELECT token_enc FROM feed_repositories LIMIT 1")
    with pytest.raises(DatabaseError, match="ACCESS_DENIED|Not enough privileges"):
        await f.record.query_one("SELECT count() FROM loom.memory")
    monkeypatch.setattr(
        feed.provider,
        "metadata",
        AsyncMock(side_effect=feed.provider.FeedProviderError("http_404")),
    )
    with pytest.raises(feed.provider.FeedProviderError):
        await feed.sync(f.record, **options)
    assert await f.readonly.query_one("SELECT count() AS n FROM github_issues") == {"n": 0}


async def test_init_upgrades_a_record_written_before_upstream_ids(feed_record, monkeypatch):
    """A record of the build before item ids followed the node id: its sync writes items
    without it, and `init` under the writer's grants adds the column and replaces the
    views. A row written before keeps the `source_id` id until the next sync fetches it,
    and then follows its node id."""
    from server.tracker.app import github_feed as feed
    from server.tracker.domain.item_ids import item_id
    from server.tracker.store import github_feed as store

    f = feed_record

    def older(statement: str) -> str:
        """`statement` as the build before upstream ids wrote it."""
        for view, table in (("github_issues", "feed_issues"), ("github_prs", "feed_prs")):
            if statement.startswith(f"CREATE TABLE IF NOT EXISTS {table} "):
                cols = {c: t for c, t in store.item_columns(view).items() if c != "upstream_id"}
                return store.create_table(table, cols, "org, repository, number")
            if statement.startswith(f"CREATE OR REPLACE VIEW {view} "):
                return statement.replace(", i.`upstream_id` AS `upstream_id`", "").replace(
                    "if(i.upstream_id != '', i.upstream_id, i.source_id)", "i.source_id"
                )
        return statement

    statements = [older(s) for s in store.statements() if not s.startswith("ALTER TABLE")]
    assert not [s for s in statements if "upstream_id" in s]
    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    issue = dict(number=1, node_id="I_kwAB1", title="Issue", created_at=stamp, updated_at=stamp)

    async def pages(repo, token, stream, since, **kwargs):
        return feed.provider.Batch([issue] if stream == "items" else [], True)

    monkeypatch.setattr(
        feed.provider,
        "metadata",
        AsyncMock(return_value=dict(id=7, full_name="widgets/repo", private=False)),
    )
    monkeypatch.setattr(feed.provider, "pages", pages)
    options = dict(
        org=f.org, owner_uuid=f.owner, repo="widgets/repo", allowed_repos={"widgets/repo"}
    )
    ids = "SELECT upstream_id, toString(id) AS id FROM github_issues"
    with monkeypatch.context() as before:
        before.setattr(feed, "SCHEMA_VERSION", 6)
        before.setattr(store, "statements", lambda: statements)
        await feed.initialize(f.record, f.org, f.owner)
        await feed.configure(
            f.record, **options, token="read-only-fixture", provider_name="github", open_repos=set()
        )
        await feed.sync(f.record, **options)
    assert (await store.owner(f.record))["schema_version"] == 6
    columns = "SELECT name FROM system.columns WHERE database = currentDatabase()"
    assert "upstream_id" not in {
        r["name"] for r in await f.record.query_all(columns + " AND table = 'feed_issues'")
    }
    # this build's sync on the older record writes the item without its node id
    await feed.sync(f.record, **options)
    await feed.initialize(f.record, f.org, f.owner)
    assert (await store.owner(f.record))["schema_version"] == feed.SCHEMA_VERSION == 8
    assert await f.record.query_all(ids) == [
        {"upstream_id": "", "id": str(item_id("issue", "widgets/repo#1"))}
    ]
    await feed.sync(f.record, **options)
    assert await f.record.query_all(ids) == [
        {"upstream_id": "I_kwAB1", "id": str(item_id("issue", "I_kwAB1"))}
    ]


async def test_a_sync_run_is_reported_on_the_sources_list_row(feed_record, monkeypatch):
    """A sync's report is a row of the deployment's store: `tracker.source.list` answers it
    on the source's row, the next run replaces it, and retiring the source empties it."""
    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo
    from server.cli import tracker_feed as cli
    from server.operations.base import Role
    from server.settings import settings
    from server.tracker.api.models import TrackerSourceListInput
    from server.tracker.app import github_feed as feed
    from server.tracker.app import sources
    from server.tracker.store import github_feed as store
    from server.tracker.store.source import qa_intel

    f = feed_record
    suffix = f.database.removeprefix("feed_")[:12]
    name, namespace = f"feed-{suffix}", f"tracker-{suffix}"
    await feed.initialize(f.record, f.org, f.owner)
    for view in store.VIEWS:
        await f.deployment.execute(
            f"GRANT SELECT ON `{f.database}`.`{view}` TO `{f.params['reader']}`"
        )
    monkeypatch.setattr(settings, "tracker_live_serve", True)
    monkeypatch.setattr(settings, "tracker_self_service_allow_private_hosts", True)
    monkeypatch.setattr(
        settings,
        "tracker_sources_json",
        json.dumps(
            {
                "sources": {
                    name: {
                        "host": settings.ch_host,
                        "port": settings.ch_port,
                        "secure": bool(settings.ch_secure),
                        "database": f.database,
                    }
                },
                "namespaces": {
                    namespace: {"org": f.org, "source": name, "repos": ["widgets/repo"]}
                },
            }
        ),
    )
    monkeypatch.setattr(
        settings,
        "tracker_credentials_json",
        json.dumps({name: {"user": f.params["reader"], "password": os.environ[f.password_env]}}),
    )
    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    issue = dict(number=1, title="Issue", body="source issue", created_at=stamp, updated_at=stamp)

    async def pages(repo, token, stream, since, **kwargs):
        return feed.provider.Batch([issue] if stream == "items" else [], True)

    monkeypatch.setattr(
        feed.provider,
        "metadata",
        AsyncMock(return_value=dict(id=7, full_name="widgets/repo", private=False)),
    )
    monkeypatch.setattr(feed.provider, "pages", pages)
    monkeypatch.setattr(feed.provider, "pull_request", AsyncMock(return_value={}))
    options = dict(
        org=f.org, owner_uuid=f.owner, repo="widgets/repo", allowed_repos={"widgets/repo"}
    )
    args = SimpleNamespace(org=f.org, source=name, repo="widgets/repo")

    async def listed():
        out = await sources.handle_tracker_source_list(TrackerSourceListInput(org=f.org))
        (row,) = [s for s in out.sources if s["name"] == name]
        return row["feed"]

    viewer = AuthInfo(
        subject="feed-viewer",
        org=f.org,
        namespaces=(namespace,),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )
    token = current_auth_var.set(viewer)
    try:
        await feed.configure(
            f.record, **options, token="read-only-fixture", provider_name="github", open_repos=set()
        )
        assert await feed.sync(f.record, **options) == dict(items=1, comments=0, review_comments=0)
        # The run happened and nothing reported it yet.
        assert await listed() is None

        await cli._report(args, f.record, f.owner, None)
        reported = await listed()
        at = datetime.fromisoformat(reported.pop("last_run_at"))
        assert reported == {"provider": "github", "ok": True, "error": ""}
        assert at.tzinfo is not None and at.microsecond == 0
        assert timedelta(0) <= datetime.now(UTC) - at < timedelta(minutes=1)

        # The next run replaces the row; its failure is a code, never its text.
        await cli._report(args, f.record, f.owner, feed.provider.FeedProviderError("x"))
        failed = await listed()
        assert (failed["provider"], failed["ok"], failed["error"]) == ("github", False, "provider")
        assert datetime.fromisoformat(failed["last_run_at"]) >= at

        await sources._forget_feed(f.org, name)
        assert await listed() is None
    finally:
        current_auth_var.reset(token)
        await qa_intel.close()


async def test_a_root_replacement_waits_for_one_sync_of_each_feed_repository(
    feed_record, monkeypatch
):
    """A feed token lies in the team's record, which the reseal does not read: each
    repository's own sync seals it again under the sealing root. One repository's
    sync makes the source's `credentials.list` row show a successful run after the root
    was replaced while another repository's token still opens only under the previous
    root, so that row is no evidence that the previous root may go: every repository the
    feed configures needs its own sync first. A failed run shows on the row. A repository
    synced with an application key holds no token to seal again; a repository the feed
    does not configure, and a source in mapping mode, are refused."""
    import dataclasses
    import secrets

    from server.auth import sealing
    from server.cli import tracker_feed as cli
    from server.core import secrets_at_rest
    from server.identity.api.models_credentials import CredentialHolder, CredentialsListInput
    from server.identity.app.credentials import handle_credentials_list
    from server.settings import settings
    from server.tracker.app import github_feed as feed
    from server.tracker.app import sources
    from server.tracker.domain import github_feed as domain
    from server.tracker.store import github_feed as store
    from server.tracker.store.source import qa_intel

    f = feed_record
    suffix = f.database.removeprefix("feed_")[:12]
    name, mapped = f"feed-{suffix}", f"mapped-{suffix}"
    a, b, c, d = (f"widgets/{x}-{suffix}" for x in "abcd")
    await feed.initialize(f.record, f.org, f.owner)
    endpoint = {
        "host": settings.ch_host,
        "port": settings.ch_port,
        "secure": bool(settings.ch_secure),
        "database": f.database,
    }
    mapping = {"tables": {"github_issues": {"source": "acme.issues", "columns": {}}}}
    monkeypatch.setattr(settings, "tracker_live_serve", True)
    monkeypatch.setattr(settings, "tracker_self_service_allow_private_hosts", True)
    monkeypatch.setattr(
        settings,
        "tracker_sources_json",
        json.dumps(
            {
                "sources": {name: endpoint, mapped: endpoint | {"mapping": mapping}},
                "namespaces": {
                    f"tracker-{suffix}": {"org": f.org, "source": name, "repos": [a, b, c, d]},
                    f"mapped-{suffix}": {"org": f.org, "source": mapped, "repos": [a]},
                },
            }
        ),
    )
    reader = {"user": f.params["reader"], "password": os.environ[f.password_env]}
    monkeypatch.setattr(
        settings, "tracker_credentials_json", json.dumps({name: reader, mapped: reader})
    )
    ids = {repo: n for n, repo in enumerate((a, b, c, d), start=7)}
    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    issue = dict(number=1, title="Issue", body="source issue", created_at=stamp, updated_at=stamp)

    async def metadata(repo, token):
        return dict(id=ids[repo], full_name=repo, private=False)

    async def pages(repo, token, stream, since, **kwargs):
        return feed.provider.Batch([issue] if stream == "items" else [], True)

    async def mint(application, repo):
        return "minted-read-only"

    monkeypatch.setattr(feed.provider, "metadata", metadata)
    monkeypatch.setattr(feed.provider, "pages", pages)
    monkeypatch.setattr(feed.provider, "pull_request", AsyncMock(return_value={}))
    github = dataclasses.replace(feed._PROVIDERS["github"], mint=mint)
    monkeypatch.setitem(feed._PROVIDERS, "github", github)
    application = feed.provider.Application("1", 2, "application-key")

    def args(repo, source=name):
        return SimpleNamespace(org=f.org, source=source, repo=repo, writer_user=f.params["writer"])

    async def root(repo):
        row = await store.repository(f.record, f.org, repo)
        return secrets_at_rest.sealed_root(domain.SECRET_PURPOSE, row["token_enc"])

    async def synced(repo, **kw):
        counts = await feed.sync(
            f.record, org=f.org, owner_uuid=f.owner, repo=repo, allowed_repos=allowed, **kw
        )
        await cli._report(args(repo), f.record, f.owner, None)
        return counts

    async def last_run():
        out = await handle_credentials_list(
            CredentialsListInput(
                org=f.org,
                kinds=["tracker_source"],
                holders=[CredentialHolder(kind="tracker_source", name=name)],
            )
        )
        (row,) = [e for e in out.credentials if e.holder and e.holder.name == name]
        return row.feed

    old, new = secrets.token_hex(32), secrets.token_hex(32)
    monkeypatch.setattr(settings, "sealing_secret", old)
    monkeypatch.setattr(settings, "sealing_secret_previous", "")
    monkeypatch.setattr(settings, "sealing_kms_key", "")
    try:
        _endpoint, allowed, open_repos, _reader = cli._registered(args(a))
        assert allowed == {a, b, c, d}
        configured = dict(
            org=f.org,
            owner_uuid=f.owner,
            allowed_repos=allowed,
            provider_name="github",
            open_repos=open_repos,
        )
        for repo in (a, b):
            await feed.configure(f.record, **configured, repo=repo, token=f"read-only-{repo}")
        await feed.configure(f.record, **configured, repo=c, token="", application=application)
        assert [await root(repo) for repo in (a, b)] == ["sealing", "sealing"]

        # The root is replaced; no reseal reaches a token in the record, so both tokens
        # stay under the previous root.
        monkeypatch.setattr(settings, "sealing_secret", new)
        monkeypatch.setattr(settings, "sealing_secret_previous", old)
        replaced = datetime.now(UTC).replace(microsecond=0)
        assert [await root(repo) for repo in (a, b)] == ["sealing_previous"] * 2

        assert await synced(a) == dict(items=1, comments=0, review_comments=0)
        ran = await last_run()
        assert ran.ok is True and ran.last_run_at >= replaced
        # The source's row says it ran, and one repository's token is still under the
        # previous root.
        assert [await root(repo) for repo in (a, b)] == ["sealing", "sealing_previous"]

        # A sync of B whose writer password is unset fails before it reaches the record.
        with pytest.raises(domain.FeedInputError) as unset:
            cli._environment(f"LOOM_FEED_TEST_UNSET_{suffix}")
        await cli._report(args(b), None, f.owner, unset.value)
        ran = await last_run()
        assert (ran.ok, ran.error) == (False, "refused")
        assert await root(b) == "sealing_previous"

        await synced(b)
        assert [await root(repo) for repo in (a, b)] == ["sealing", "sealing"]
        assert (await last_run()).ok is True

        # The previous root is removed: every configured repository's next run opens.
        monkeypatch.setattr(settings, "sealing_secret_previous", "")
        for repo in (a, b):
            assert await synced(repo) == dict(items=1, comments=0, review_comments=0)
        assert await synced(c, application=application) == dict(
            items=1, comments=0, review_comments=0
        )
        assert (await store.repository(f.record, f.org, c))["token_enc"] == ""

        with pytest.raises(domain.FeedInputError, match="repository feed is not configured"):
            await feed.sync(f.record, org=f.org, owner_uuid=f.owner, repo=d, allowed_repos=allowed)
        with pytest.raises(
            domain.FeedInputError,
            match="feed requires a registered source exposing the contract views",
        ):
            cli._registered(args(a, source=mapped))
    finally:
        secrets_at_rest._reset_for_tests()
        sealing._reset_for_tests()
        await sources._forget_feed(f.org, name)
        await qa_intel.close()


async def test_cli_initializes_the_owned_record_using_explicit_writer(feed_record):
    from server.settings import settings
    from server.tracker.store import github_feed as store

    f = feed_record
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "server.cli",
        "tracker-feed",
        "init",
        "--org",
        f.org,
        "--host",
        settings.ch_host,
        "--port",
        str(settings.ch_port),
        "--database",
        f.database,
        "--insecure",
        "--writer-user",
        f.params["writer"],
        "--writer-password-env",
        f.password_env,
        env=dict(os.environ, LOOM_TRACKER_SELF_SERVICE_ALLOW_PRIVATE_HOSTS="true"),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), 30)
        assert process.returncode == 0, stderr.decode()
        assert json.loads(stdout) == {"initialized": True}
        owner = await store.owner(f.record)
        assert owner and owner["org"] == f.org and str(owner["owner_uuid"]) == f.owner
    finally:
        if process.returncode is None:
            process.terminate()
            await process.wait()
