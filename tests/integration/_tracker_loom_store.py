"""A tracker binding on Loom's store over a small corpus, read in this process: the
`synced_issues_corpus` fixture and the callers its tests read as.

Two read namespaces each hold the issues of one repository, written as the `github` sync
writes them (`native_write`) for a source whose credential opens the GitHub API held in
memory (`tests/unit/github_issues_fake.py`), so a test can run a sync turn over it.
`team` holds `acme/widgets` issues 1 to 5, issue 3 without GitHub's node id, as a build
before documents carried it stored it; `other` holds `acme/gadgets` issue 9, whose title
holds a nonce. Strong links: widgets 2 is a duplicate of widgets 1 and widgets 4
references it, both stated in `team`, and gadgets 9, stated in `other`, references it.
The binding `code` (`tracker.source.add` with `store: loom`, by an admin of every
namespace) reads both namespaces for the tracker namespace `qa`, over both repositories.

Every replica counts as running this build (the add's and the links read's fleet gates).
A test reads as one of the callers it names with `as_caller`; `tracker_namespace_issue`
stores an issue in the tracker namespace itself, and `link_repository` links a code
namespace to it, which a reader of the code namespace then reaches with no role on it."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest

from tests.integration import _in_process
from tests.integration._eventually import eventually
from tests.integration._item_links import Link, write_links
from tests.integration._resources import unique_org
from tests.integration._sources import put_source

REPO, OTHER_REPO = "acme/widgets", "acme/gadgets"
# a repository outside the binding, whose issue `tracker_namespace_issue` stores
TOOLS = "acme/tools"
SOURCE, BINDING = "issues", "code"
# (number, title, GitHub's node id, minutes after the fake's epoch it was opened)
WIDGETS: tuple[tuple[int, str, str, int], ...] = (
    (1, "Crash on start when the cache is cold", "I_w1", 10),
    (2, "Crash on start after an upgrade", "I_w2", 20),
    (3, "Settings page renders blank in dark mode", "", 30),
    (4, "Cache eviction stalls the start", "I_w4", 40),
    (5, "Typo in the install guide", "I_w5", 50),
)
GADGET = 9
# Issue 3's node id, which a later sync reads
NODE_3 = "I_w3"


@dataclass(frozen=True)
class Corpus:
    org: str
    team: str
    other: str
    tracker: str
    # the nonce in the title and body of the one issue of `other`
    canary: str
    # the GitHub API the sources read
    hub: Any
    # the App key of both sources' credential
    key: str

    def address(self, number: int, repo: str = REPO) -> str:
        return f"github://{repo}/issues/{number}"

    def admin(self) -> Any:
        return caller(self.org, (self.team, self.other, self.tracker), "admin")

    def reader(self) -> Any:
        """A viewer of the tracker namespace and of both read namespaces."""
        return caller(self.org, (self.team, self.other, self.tracker))

    def team_viewer(self) -> Any:
        """A viewer of the tracker namespace and of `team` alone."""
        return caller(self.org, (self.team, self.tracker))

    def repository_reader(self, code: str) -> Any:
        """A viewer of the code namespace `code` and of both read namespaces, with no role
        on the tracker namespace."""
        return caller(self.org, (code, self.team, self.other), subject="tracker-repository-reader")


def caller(
    org: str, namespaces: tuple[str, ...], role: str = "viewer", *, subject: str = ""
) -> Any:
    """A person holding `role` on `namespaces` alone, named `subject` or after the two."""
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    return AuthInfo(
        subject=subject or f"tracker-{role}-{len(namespaces)}",
        org=org,
        namespaces=namespaces,
        roles=(Role[role.upper()],),
        is_service_account=False,
    )


def as_caller(auth: Any) -> None:
    """The reads after it run as `auth`, with no row a read cached for another caller."""
    from server.auth.context import set_current_auth
    from server.tracker.store.source import reset_cache_for_tests

    set_current_auth(auth)
    reset_cache_for_tests()


async def _write_issues(corpus: Corpus, namespace: str, repo: str) -> None:
    """The fake's issues of `repo`, written as the GitHub sync writes them."""
    from server.knowledge.app import native_write
    from server.knowledge.domain.kinds import github
    from server.knowledge.domain.kinds.issues import compose_issue
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import sources as store
    from server.memory.domain.provenance import pipeline_actor

    src = await store.get_source(corpus.org, namespace, SOURCE)
    assert src is not None
    item = github.repositories_of(src)[repo]
    for entry in corpus.hub.issues[repo]:
        record = github.record_of(entry, [], repo)
        composed = compose_issue(record, github.ignore_lists(record, item), store_kind="github")
        assert composed is not None
        with pipeline_actor(SYNC_WORKER_ACTOR):
            written = await native_write.write_native(
                src, github.document(entry, composed, repo, digest="")
            )
        assert written == "written", entry["number"]


def _register_source(ch_client: Any, org: str, namespace: str, repo: str, key: str) -> None:
    """A GitHub source over `repo`, as an add stores it (an add reads the App's
    installation)."""
    from server.core.secrets_at_rest import seal
    from tests.unit.github_issues_fake import credential

    owner, name = repo.split("/")
    item = {"type": "repository", "id": repo, "owner": owner, "name": name}
    put_source(
        ch_client,
        {
            "org": org,
            "namespace": namespace,
            "name": SOURCE,
            "source_id": str(uuid.uuid4()),
            "kind": "github",
            "config_json": "{}",
            "items_json": json.dumps([item], sort_keys=True),
            "credential_enc": seal("knowledge_sources.credential", credential(key)),
            "created_by": "ana",
            "active": True,
        },
    )


async def tracker_namespace_issue(ch_client: Any, corpus: Corpus, number: int, title: str) -> str:
    """`TOOLS` issue `number`, titled `title`, stored in the tracker namespace itself as the
    GitHub sync writes it, with a strong link stated there from it to widgets issue 1: a
    document and a link only a caller who reads the tracker namespace reads. Its address."""
    corpus.hub.repo(TOOLS)
    corpus.hub.issue(
        TOOLS, number, title=title, body=f"{title}.", node_id=f"I_t{number}", created=5, updated=5
    )
    _register_source(ch_client, corpus.org, corpus.tracker, TOOLS, corpus.key)
    await _write_issues(corpus, corpus.tracker, TOOLS)

    async def stored() -> bool:
        return _documents(ch_client, corpus.org, (corpus.tracker,)) >= 1

    await eventually(stored, max_wait=30, description="the tracker namespace's issue was delivered")
    address = corpus.address(number, TOOLS)
    write_links(
        ch_client,
        corpus.org,
        Link(corpus.tracker, address, address, corpus.address(1), "references"),
    )
    return address


def link_repository(monkeypatch: pytest.MonkeyPatch, corpus: Corpus, code: str) -> None:
    """The code namespace `code` links the tracker namespace, as a maintainer's link does,
    for the rest of the test: a STANDARD tracker namespace then answers a tracker op
    addressed to `code` for whoever reads `code`."""
    from server.tracker.app import binding

    async def unchanged(*, force: bool = False) -> None:
        return None

    monkeypatch.setattr(binding, "refresh_overrides", unchanged)
    monkeypatch.setattr(binding, "_OVERRIDES", {(corpus.org, code): corpus.tracker})


def _documents(ch_client: Any, org: str, namespaces: tuple[str, ...]) -> int:
    return int(
        ch_client.query(
            "SELECT count() FROM loom.documents FINAL WHERE org = {org:String} "
            "AND namespace IN {ns:Array(String)} AND superseded_at IS NULL",
            parameters={"org": org, "ns": list(namespaces)},
        ).result_rows[0][0]
    )


async def _delivered(ch_client: Any, corpus: Corpus) -> None:
    """Wait until ClickHouse holds every issue's document: under the Postgres authority
    they are delivered from the heads."""
    want = len(WIDGETS) + 1

    async def every_issue() -> bool:
        return _documents(ch_client, corpus.org, (corpus.team, corpus.other)) >= want

    await eventually(every_issue, max_wait=30, description="the issues' documents were delivered")


@pytest.fixture
async def synced_issues_corpus(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Any]:
    from server.auth import machines
    from server.auth.context import current_auth, set_current_auth
    from server.core.ch import set_query_tag
    from server.settings import settings
    from server.tracker.api.models import TrackerSourceAddInput, TrackerSourceNamespaceSpec
    from server.tracker.app import registry_sources
    from server.tracker.app.sources import handle_tracker_source_add
    from server.tracker.domain import sources as tracker_sources
    from server.tracker.store.source import reset_cache_for_tests
    from tests.unit.github_issues_fake import FakeGitHub, pem

    key, public = pem()
    suffix = uuid.uuid4().hex[:8]
    corpus = Corpus(
        org=unique_org("tracker-loom"),
        team=f"team-{suffix}",
        other=f"other-{suffix}",
        tracker=f"qa-{suffix}",
        canary=f"zq{uuid.uuid4().hex[:12]}",
        hub=FakeGitHub(public),
        key=key,
    )
    for repo in (REPO, OTHER_REPO):
        corpus.hub.repo(repo)
    for number, title, node_id, minute in WIDGETS:
        corpus.hub.issue(
            REPO,
            number,
            title=title,
            body=f"{title}: seen on every start.",
            node_id=node_id,
            created=minute,
            updated=minute,
        )
    corpus.hub.issue(
        OTHER_REPO,
        GADGET,
        title=f"Crash on start of the panel {corpus.canary}",
        body=f"The panel crashes on start, {corpus.canary}.",
        node_id="I_g9",
        created=15,
        updated=15,
    )

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(machines, "fleet_state", every_replica_current)
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    monkeypatch.setattr(settings, "tracker_live_serve", True)
    before = current_auth()
    async with _in_process.stores():
        set_query_tag("test.tracker_loom_store")
        try:
            for namespace, repo in ((corpus.team, REPO), (corpus.other, OTHER_REPO)):
                _register_source(ch_client, corpus.org, namespace, repo, key)
                await _write_issues(corpus, namespace, repo)
            await _delivered(ch_client, corpus)
            gadget = corpus.address(GADGET, OTHER_REPO)
            one = corpus.address(1)
            write_links(
                ch_client,
                corpus.org,
                Link(corpus.team, corpus.address(2), corpus.address(2), one, "duplicate_of"),
                Link(corpus.team, corpus.address(4), corpus.address(4), one, "references"),
                Link(corpus.other, gadget, gadget, one, "references"),
            )
            as_caller(corpus.admin())
            await handle_tracker_source_add(
                TrackerSourceAddInput(
                    org=corpus.org,
                    name=BINDING,
                    store="loom",
                    store_spec={"read_namespaces": [corpus.team, corpus.other]},
                    namespaces=[
                        TrackerSourceNamespaceSpec(
                            namespace=corpus.tracker, repos=[REPO, OTHER_REPO]
                        )
                    ],
                )
            )
            yield corpus
        finally:
            as_caller(corpus.admin())
            found = registry_sources.find(corpus.org, BINDING)
            if found is not None:
                await registry_sources.deactivate_source(found)
            set_current_auth(before)
            tracker_sources.reset_for_tests()
            reset_cache_for_tests()
