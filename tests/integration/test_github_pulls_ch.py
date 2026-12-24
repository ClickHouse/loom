"""A `github` source's pull requests against a real ClickHouse: sync turns run in this
process over the GitHub API of the unit tests' fake (`tests.unit.github_issues_fake`)
write a pull request with its comments and reviews and the facets the kind's default
rules derive from its metadata; a source whose item does not set `pulls` stores none; an
issue a previous build stored without GitHub's node id gets it from one turn, its text
unchanged; and a review that leaves the listing's `updated_at` in place reaches the copy
through the turn's revalidation pass, as a new version.

A defect these fail on: a facet ClickHouse refuses or the defaults do not reach, a pull
request written without `pulls`, a node id that never lands on a stored issue, and a
revalidation pass that does not run at the end of the turn, does not hand the open pull
request over or loses its write. On this test's org only; skips without LOOM_CH_HOST."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest

from server.core.datetimes import utc_now
from server.core.secrets_at_rest import seal
from server.knowledge.app import (
    item_links_read,
    item_links_write,
    links_expand,
    native_write,
    revalidation,
    source_sync,
)
from server.knowledge.domain.kinds import github
from server.knowledge.domain.kinds.issues import compose_issue
from server.knowledge.domain.source_fields import DOCUMENT_ID_KEY
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import sources as sources_store
from server.memory.domain.provenance import pipeline_actor
from tests.integration._in_process import stores
from tests.integration._resources import unique_org
from tests.integration._sources import put_source
from tests.unit.github_issues_fake import READ_ONLY, FakeGitHub, credential, pem

pytestmark = pytest.mark.usefixtures("ch_target_required")

NAME = "repos"
REPO = "acme/api"
ITEM = {"type": "repository", "id": REPO, "owner": "acme", "name": "api"}
READS_PULLS = {**READ_ONLY, "pull_requests": "read"}
PULL = github.pull_address(REPO, 7)
ISSUE = github.address(REPO, 5)


@pytest.fixture(scope="module")
def key() -> tuple[str, Any]:
    return pem()


@pytest.fixture
def hub(key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub(key[1]).install(monkeypatch)
    fake.repo(REPO)
    return fake


@pytest.fixture
def gate_open(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every live replica runs the link writers and reads the link tables, so a write
    derives its facets."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(item_links_read, "fleet_at_cached", opened)
    monkeypatch.setattr(links_expand, "fleet_at_cached", opened)
    yield


def _seed(ch_client: Any, key: str, org: str, ns: str, **item: Any) -> None:
    """A source of the one repository REPO, its item with `item`, as an add stores it."""
    put_source(
        ch_client,
        {
            "org": org,
            "namespace": ns,
            "name": NAME,
            "source_id": str(uuid.uuid4()),
            "kind": "github",
            "config_json": "{}",
            "items_json": json.dumps([ITEM | item], sort_keys=True),
            "credential_enc": seal("knowledge_sources.credential", credential(key)),
            "created_by": "ana",
            "active": True,
        },
    )


def _scope() -> tuple[str, str]:
    return unique_org("github-pulls"), f"gp-{uuid.uuid4().hex[:8]}"


async def _turn(org: str, ns: str) -> source_sync.TurnResult:
    """One turn of the source, as a pass runs it."""
    src = await sources_store.get_source(org, ns, NAME)
    assert src is not None
    run = source_sync.Pass(budget=source_sync._budget(), left=40)
    turn = await source_sync._sync_turn(src, run, source_sync.PassResult())
    assert turn is not None and turn.status == "ok", turn
    return turn


def _live(ch_client: Any, org: str, ns: str) -> dict[str, tuple[str, dict[str, Any], int]]:
    """Each live document of the namespace: its text, metadata and version."""
    rows = ch_client.query(
        "SELECT source_uri, content, metadata, version FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND superseded_at IS NULL",
        parameters={"org": org, "ns": ns},
    ).result_rows
    return {uri: (text, json.loads(meta), int(v)) for uri, text, meta, v in rows}


def _facets(ch_client: Any, org: str) -> dict[str, dict[str, str]]:
    """The live facet values of `org`, by item and field."""
    rows = ch_client.query(
        "SELECT source_uri, field, value FROM loom.document_facets FINAL "
        "WHERE org = {org:String} AND removed = 0",
        parameters={"org": org},
    ).result_rows
    found: dict[str, dict[str, str]] = {}
    for uri, field, value in rows:
        found.setdefault(uri, {})[field] = value
    return found


def _merged_pull(hub: FakeGitHub) -> None:
    """Issue 5, and pull request 7 merged into `main` with a comment and an approval."""
    hub.permissions = dict(READS_PULLS)
    hub.issue(REPO, 5, updated=10, node_id="I_5")
    hub.comment(REPO, 7, body="Does it cover the archive export?", minute=11)
    hub.review(REPO, 7, state="APPROVED", body="Ship it.", minute=12)
    hub.issue(REPO, 7, updated=13, pull_request=True, node_id="I_7", merged=13)


async def test_a_pull_request_is_stored_with_its_reviews_and_default_facets(
    ch_client: Any, key: tuple[str, Any], hub: FakeGitHub, gate_open: None
) -> None:
    """Fails when the pull request is not written with its comment and review, carries
    the issue entry's node id, or misses a facet the kind's default rules derive, or when
    the issue takes one."""
    org, ns = _scope()
    _seed(ch_client, key[0], org, ns, pulls=True)
    _merged_pull(hub)
    async with stores():
        await _turn(org, ns)
    live = _live(ch_client, org, ns)
    text, meta, _ = live[PULL]
    assert "Does it cover the archive export?" in text and "Review (approved):\n\nShip it." in text
    assert (meta[DOCUMENT_ID_KEY], live[ISSUE][1][DOCUMENT_ID_KEY]) == ("PR_acme_api_7", "I_5")
    facets = _facets(ch_client, org)
    assert set(facets[PULL]) == {"state", "merged_at", "base_ref", "head_ref", "merge_commit"}
    assert (facets[PULL]["state"], facets[PULL]["base_ref"]) == ("merged", "main")
    assert ISSUE not in facets


async def test_a_source_whose_item_does_not_set_pulls_stores_no_pull_request(
    ch_client: Any, key: tuple[str, Any], hub: FakeGitHub
) -> None:
    org, ns = _scope()
    _seed(ch_client, key[0], org, ns)
    _merged_pull(hub)
    async with stores():
        await _turn(org, ns)
    assert set(_live(ch_client, org, ns)) == {ISSUE}
    assert hub.pull_numbers() == []


async def test_an_issue_stored_without_its_node_id_gets_it_from_one_turn(
    ch_client: Any, key: tuple[str, Any], hub: FakeGitHub
) -> None:
    """Fails when the turn does not fetch the issue again at its stored revision, or
    writes another text than the one stored."""
    org, ns = _scope()
    _seed(ch_client, key[0], org, ns)
    entry = hub.issue(REPO, 5, updated=10)
    async with stores():
        src = await sources_store.get_source(org, ns, NAME)
        assert src is not None
        # As a previous build wrote it: the same composition, without the node id.
        record = github.record_of(entry, [], REPO)
        composed = compose_issue(record, github.ignore_lists(record, ITEM), store_kind="github")
        assert composed is not None
        with pipeline_actor(SYNC_WORKER_ACTOR):
            doc = github.document(entry, composed, REPO, digest="")
            assert await native_write.write_native(src, doc) == "written"
        before, meta, version = _live(ch_client, org, ns)[ISSUE]
        assert DOCUMENT_ID_KEY not in meta
        hub.issue(REPO, 5, updated=10, node_id="I_5")
        await _turn(org, ns)
    text, meta, again = _live(ch_client, org, ns)[ISSUE]
    assert meta[DOCUMENT_ID_KEY] == "I_5" and again > version
    assert text == before and meta["source_revision"] == entry["updated_at"]


async def test_a_review_that_leaves_the_stamp_reaches_the_copy_through_revalidation(
    ch_client: Any, key: tuple[str, Any], hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the turn's last phase does not hand the open pull request to the github
    revalidator, which writes the review its listing does not show as a new version at
    the stored revision, or records no rotation."""
    org, ns = _scope()
    _seed(ch_client, key[0], org, ns, pulls=True)
    hub.permissions = dict(READS_PULLS)
    hub.issue(REPO, 7, updated=13, pull_request=True)
    async with stores():
        await _turn(org, ns)
        _, meta, version = _live(ch_client, org, ns)[PULL]
        # A bot's review, which leaves the listing's `updated_at` as it was, and the
        # pass ten days on, when the copy is due.
        hub.review(REPO, 7, state="COMMENTED", body="Coverage fell by 2%.", minute=20)
        later = utc_now() + timedelta(days=10)
        monkeypatch.setattr(revalidation, "_now", lambda: later)
        turn = await _turn(org, ns)
    text, again, version_after = _live(ch_client, org, ns)[PULL]
    assert "Review (commented):\n\nCoverage fell by 2%." in text and version_after > version
    assert again["source_revision"] == meta["source_revision"]
    assert again["source_text_sha256"] != meta["source_text_sha256"]
    last = turn.kind_state[revalidation.STATE_KEY]["last"]
    assert (last["pass"], last["checked"], last["changed"], last["gone"]) == ("complete", 1, 1, 0)
