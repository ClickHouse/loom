"""A `github` source's links against a ClickHouse server, through the link writer and
`knowledge.get` in this process (`tests/integration/_in_process.py`), with the
namespace's own relation registry and every live replica past the kind's gate: a pull
request and the issue it closes, both stored, read as one strong `fixes` link whose
asserters are both sides' rules, and as one with the pull request's rule alone when the
issue was stored without its facts; a pull request that closes another repository's
issue 12 gives `acme/api#12` no link; an issue's `duplicate_of` link is gone once a sync
writes the issue unmarked; an issue that names a pull request's merge commit reads a
`references` link to the pull request, which reads it back, while a commit past the
alias bound resolves to nothing; and a backport rule's `backport_of` link resolves to
the original and is retracted once the rule is removed.

A defect these fail on: a read that serves the two rows of one link as two links or
drops an asserter; a closing reference resolved in the pull request's own repository; an
unmark that leaves its link; a commit alias the resolver does not follow, or one past the
bound; a backport link left once its rule is gone. The stored rows of each case are the
unit tests' (`tests/unit/test_github_links.py`, `tests/unit/test_backport_rules.py`),
with the store in memory. Skips without LOOM_CH_HOST. Every repository, issue, pull
request and commit is made up here."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core import instances
from server.core.datetimes import naive_utc_now_ms
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.api.models_links import LinksRequest
from server.knowledge.app import item_links_read, item_links_write, links_expand, source_profile
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.app.document_reads import handle_knowledge_get
from server.knowledge.domain.kinds import github
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import sources as sources_store
from server.knowledge.store.documents import DocumentRow
from server.operations.base import Role
from server.settings import settings
from tests.integration._in_process import stores
from tests.integration._mirrored_copy import document
from tests.integration._resources import unique_org
from tests.integration._sources import put_source
from tests.unit._fleet import fleet_schema

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "eng"
NAME = "repos"
REPO = "acme/api"
ITEM = {"type": "repository", "id": REPO, "owner": "acme", "name": "api"}
PULL = "github://acme/api/pull/9"
ISSUE = "github://acme/api/issues/3"
MERGE, HEAD = "a" * 40, "b" * 40
RULE = {
    "name": "release-backport",
    "head_branch": r"backport/[^/]+/(?P<n>[0-9]+)",
    "reference": "head_branch",
}


@pytest.fixture
def gate_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every live replica runs the link writers, reads the link tables, derives a github
    item's links and keeps backport rules; this process sends no heartbeat."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(item_links_read, "fleet_at_cached", opened)
    monkeypatch.setattr(links_expand, "fleet_at_cached", opened)
    monkeypatch.setattr(source_profile.instances, "fleet_state_cached", opened)
    fleet_schema(monkeypatch, instances.schema_version())


def _caller(org: str, subject: str, role: Role) -> AuthInfo:
    return AuthInfo(
        subject=subject, org=org, namespaces=(NS,), roles=(role,), is_service_account=True
    )


async def _as[T](caller: AuthInfo, call: Callable[[], Awaitable[T]]) -> T:
    token = current_auth_var.set(caller)
    try:
        return await call()
    finally:
        current_auth_var.reset(token)


async def _source(ch_client: Any, org: str) -> KnowledgeSource:
    """A github source over one repository, as an add stores it (an add needs a
    reachable installation)."""
    put_source(
        ch_client,
        {
            "org": org,
            "namespace": NS,
            "name": NAME,
            "source_id": str(uuid4()),
            "kind": "github",
            "config_json": "{}",
            "items_json": json.dumps([ITEM], sort_keys=True),
            "credential_enc": "not-sealed",
            "created_by": "ana",
            "active": True,
        },
    )
    src = await sources_store.get_source(org, NS, NAME)
    assert src is not None
    return src


async def _synced(
    org: str, uri: str, title: str, content: str = "", *, revision: int = 1, **facts: Any
) -> WriteContext:
    """`uri` stored in NS as the github sync writes it, its `facts` in its metadata, and
    the write its links are derived from; a later `revision` is that write alone, over
    the row the first one stored."""
    metadata = {"source_kind": "github", **facts}
    tags = (f"source:{NAME}",)
    if revision == 1:
        await document(
            org,
            NS,
            uri,
            content or title,
            title=title,
            tags=tags,
            actor=SYNC_WORKER_ACTOR,
            metadata=metadata,
            source_class="imported",
        )
    row = DocumentRow(
        org=org,
        namespace=NS,
        source_uri=uri,
        doc_id=f"id:{uri}",
        title=title,
        content=content or title,
        tags=list(tags),
        metadata=json.dumps(metadata),
        version=revision,
        ingested_at=naive_utc_now_ms(),
        actor=SYNC_WORKER_ACTOR,
        source_class="imported",
        revision=revision,
        content_sha256=f"sha:{uri}:{revision}",
        agent="sync",
        user_id="-",
        session_id="-",
    )
    return WriteContext(org, NS, uri, "test", SYNC_WORKER_ACTOR, None, row)


async def _edges(org: str, uri: str) -> list[tuple[str, str, str, str, list[str]]]:
    """Each link `knowledge.get` serves a namespace reader of `uri`: (from, to, relation
    as `uri` reads it, authority, asserters)."""
    reader = _caller(org, "bo@example.com", Role.VIEWER)
    got = await _as(
        reader,
        lambda: handle_knowledge_get(
            KnowledgeGetInput(
                org=org, namespace=NS, source_uri=uri, links=LinksRequest(authority="all")
            )
        ),
    )
    assert got.graph is not None
    return sorted(
        (e.from_, e.to, e.relation, e.authority, sorted(e.asserters)) for e in got.graph.edges
    )


async def test_a_pull_request_and_the_issue_it_closes_read_as_one_strong_link(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("github-closes")
    other = "github://acme/api/issues/12"
    async with stores():
        await _source(ch_client, org)
        issue = await _synced(org, ISSUE, "#3 Exports time out", **{github.CLOSED_BY_KEY: [PULL]})
        pull = await _synced(
            org,
            PULL,
            "#9 Retry the export",
            # its own repository's issue 3, and another repository's issue 12
            **{github.CLOSES_KEY: [ISSUE, "github://globex/web/issues/12"]},
        )
        bare = await _synced(org, other, "#12 Fixture for the export")
        await item_links_write.on_wave([issue, pull, bare])
        from_issue = await _edges(org, ISSUE)
        from_pull = await _edges(org, PULL)
        unrelated = await _edges(org, other)
    both = ["field:source_closed_by", "field:source_closes"]
    assert from_issue == [(PULL, ISSUE, "fixed_by", "strong", both)]
    assert from_pull == [(PULL, ISSUE, "fixes", "strong", both)]
    # another repository's issue 12 is not this one
    assert unrelated == []


async def test_an_issue_stored_without_its_facts_reads_the_pull_request_s_rule_alone(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("github-one-side")
    async with stores():
        await _source(ch_client, org)
        issue = await _synced(org, ISSUE, "#3 Exports time out")
        pull = await _synced(org, PULL, "#9 Retry the export", **{github.CLOSES_KEY: [ISSUE]})
        await item_links_write.on_wave([issue, pull])
        from_issue = await _edges(org, ISSUE)
    assert from_issue == [(PULL, ISSUE, "fixed_by", "strong", ["field:source_closes"])]


async def test_an_unmarked_issue_loses_its_duplicate_link(ch_client: Any, gate_open: None) -> None:
    org = unique_org("github-duplicate")
    kept = "github://acme/api/issues/1"
    async with stores():
        await _source(ch_client, org)
        await item_links_write.on_wave([await _synced(org, kept, "#1 Exports are slow")])
        marked = await _synced(
            org, ISSUE, "#3 Exports time out", **{github.DUPLICATE_OF_KEY: [kept]}
        )
        await item_links_write.on_wave([marked])
        before = await _edges(org, ISSUE)
        # the issue's next change: unmarked, its state reason no longer `duplicate`
        unmarked = await _synced(org, ISSUE, "#3 Exports time out", revision=2)
        await item_links_write.on_wave([unmarked])
        after = await _edges(org, ISSUE)
    assert before == [(ISSUE, kept, "duplicate_of", "strong", ["field:source_duplicate_of"])]
    assert after == []


async def test_an_issue_naming_a_merge_commit_links_the_pull_request_that_holds_it(
    ch_client: Any, gate_open: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # one commit aliased: the merge commit, then the head commit past the bound
    monkeypatch.setattr(settings, "knowledge_change_alias_commits_max", 1)
    org = unique_org("github-commits")
    named_head = "github://acme/api/issues/4"
    async with stores():
        await _source(ch_client, org)
        pull = await _synced(
            org, PULL, "#9 Retry the export", **{github.COMMITS_KEY: [MERGE, HEAD]}
        )
        issue = await _synced(org, ISSUE, "#3 Exports time out", f"Fixed in {MERGE}.")
        other = await _synced(org, named_head, "#4 Exports stall", f"The branch was at {HEAD}.")
        await item_links_write.on_wave([pull, issue, other])
        from_issue = await _edges(org, ISSUE)
        from_other = await _edges(org, named_head)
        from_pull = await _edges(org, PULL)
    asserter = ["extractor:repos/commit_references@1"]
    assert [(f, t, r, a) for f, t, r, _, a in from_issue] == [(ISSUE, PULL, "references", asserter)]
    # the issue that names the head commit, past the bound, reaches no pull request
    assert [t for _, t, *_ in from_other if t == PULL] == []
    assert [(f, t, r) for f, t, r, _, _ in from_pull] == [(ISSUE, PULL, "referenced_by")]


async def test_a_backport_link_resolves_and_goes_with_its_rule(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("github-backports")
    original = "github://acme/api/pull/12345"
    carried = "github://acme/api/pull/12400"
    admin = _caller(org, "ops@example.com", Role.ADMIN)
    async with stores():
        src = await _source(ch_client, org)
        ruled = SourceProfile.model_validate({"backports": [RULE]})
        await _as(admin, lambda: source_profile.apply(src, ruled))
        await item_links_write.on_wave([await _synced(org, original, "#12345 Fix the export")])
        head = {github.HEAD_REF_KEY: "backport/v2/12345"}
        await item_links_write.on_wave(
            [await _synced(org, carried, "#12400 Fix the export on v2", **head)]
        )
        linked = await _edges(org, carried)
        cleared = SourceProfile.model_validate({"backports": []})
        await _as(admin, lambda: source_profile.apply(src, cleared))
        # the source's stored item derived again under the profile without the rule
        await item_links_write.on_wave(
            [await _synced(org, carried, "#12400 Fix the export on v2", revision=2, **head)]
        )
        unlinked = await _edges(org, carried)
    assert linked == [(carried, original, "backport_of", "strong", ["field:backports"])]
    assert unlinked == []
