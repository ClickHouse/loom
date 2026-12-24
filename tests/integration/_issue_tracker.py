"""Issues, the changes that fix them and the HTTP calls that read them, for the
integration tests of link filters and of listings by facet and link filters.

`Tracker` posts the ops of one namespace as one token and reads `loom_search` over MCP.
`issues_with_facets_and_fixes` builds a namespace whose issues a source with a facet
profile syncs, each dated and holding its `state` and `component` (`ISSUES`). A change of
the namespace fixes some of them, a change of a namespace the reader cannot read fixes
one more, and a mirrored issue's access list admits one person, not the reader. The
issues are written by the sync's own write in this process, against the server's stores
(`process_stores`), and the links are stored as an item's derivation stores them
(`_item_links`).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NamedTuple

import httpx
import pytest

from tests.integration._item_links import Link, write_links
from tests.integration._mirrored_copy import MirroredCopy
from tests.integration._resources import past_rate_limit_sync, unique_org

NO_FIX = {"relations": ["fixes"], "direction": "in"}
CHANGE = "changes/7.md"
# A change of the namespace the reader cannot read.
HIDDEN_CHANGE = "changes/9.md"
ISSUE_BASE = "https://tracker.example.com/acme/issues/"
# The kind of the issues' source: a seeded source's own (`seed_source`), whose items are
# file-store items of the shape `_synced` writes (`id`, `name`, `modifiedTime`). A listing
# filters by it as by any kind.
ISSUE_KIND = "gdrive"
# The name of the issues' source.
SOURCE = "tickets"


@dataclass
class Tracker:
    """The ops of the namespace `ns` of `org`, called as `token`."""

    base: str
    org: str
    ns: str
    token: str
    word: str = ""

    def post(self, op: str, **body: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.token}"}
        payload = {"org": self.org, "namespace": self.ns, **body}
        return past_rate_limit_sync(
            lambda: httpx.post(f"{self.base}/v1/{op}", json=payload, headers=headers, timeout=60)
        )

    def ok(self, op: str, **body: Any) -> dict[str, Any]:
        r = self.post(op, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        answer = dict(r.json())
        assert "ignored_args" not in answer, answer["ignored_args"]
        return answer

    def mcp_search(self, toolset: str = "core", **arguments: Any) -> dict[str, Any]:
        """The knowledge section of `loom_search` over MCP on the listing `toolset`, which
        reads the token's namespace."""
        r = past_rate_limit_sync(
            lambda: httpx.post(
                f"{self.base}/mcp",
                params={"toolset": toolset},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "loom_search", "arguments": arguments},
                },
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Mcp-Session-Id": uuid.uuid4().hex,
                    "Accept": "application/json, text/event-stream",
                },
                timeout=60,
            )
        )
        assert r.status_code == 200, r.text[:400]
        result = r.json()["result"]
        assert result.get("isError") is not True, result
        return dict(result["structuredContent"]["knowledge"])


class Issue(NamedTuple):
    """An issue's state, its component ("" for none), its day of March and the change
    that fixes it ("" for none)."""

    state: str
    component: str
    day: int
    fixed_by: str = ""


ISSUES: dict[str, Issue] = {
    "1": Issue("closed", "api", 1, CHANGE),
    "2": Issue("closed", "api", 2),
    "3": Issue("open", "web", 3, CHANGE),
    "4": Issue("closed", "web", 4),
    "5": Issue("closed", "web", 5, CHANGE),
    "6": Issue("closed", "", 6),
    "7": Issue("closed", "api", 7, HIDDEN_CHANGE),
    "8": Issue("open", "api", 8),
}
# The closed issues no change the reader can read fixes, newest first: the fix of issue 7
# stated where the reader cannot read tells it nothing.
UNFIXED = [ISSUE_BASE + n for n in ("7", "6", "4", "2")]
# The listing of UNFIXED, with its components counted.
UNFIXED_LISTING: dict[str, Any] = {
    "query": "",
    "kinds": [ISSUE_KIND],
    "facets": {"state": "closed"},
    "not_linked": NO_FIX,
    "facet_counts": ["component"],
}
UNFIXED_COMPONENTS = {
    "values": [{"value": "api", "count": 2}, {"value": "web", "count": 1}],
    "other_count": 0,
    "distinct_values": 2,
    "missing": 1,
}


@dataclass
class IssueWorld:
    """The issues' namespace as its reader, who reads it alone; the writer's token, the
    namespace the reader cannot read, and the mirrored issue, which its list admits to
    the person of the token `owner` and to no one else."""

    reader: Tracker
    writer: str
    restricted: str
    copy: MirroredCopy
    owner: str


def facet_row(org: str, namespace: str, uri: str, field: str, value: str) -> dict[str, Any]:
    """One live facet value of the item at `uri`, as a sync stores it."""
    return {
        "org": org,
        "namespace": namespace,
        "field": field,
        "value": value,
        "source_uri": uri,
        "value_type": "keyword",
        "version": 1,
    }


async def issues_with_facets_and_fixes(
    base: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> IssueWorld:
    """`ISSUES` synced to a namespace of a new org, CHANGE written there and
    HIDDEN_CHANGE in a namespace the reader cannot read, each linked to the issues it
    fixes, and a closed mirrored issue of component `api` that only its owner reads."""
    from server.core.ch import get_client
    from server.knowledge.app import item_links_write
    from server.knowledge.domain.access_list import AccessList
    from tests.integration import _mirrored_copy
    from tests.integration._consolidation import process_stores
    from tests.integration._in_process import drain

    async def opened() -> bool:
        return True

    # The writes of this process run as a fleet that runs the link writers does.
    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    org, tag = unique_org("issues"), uuid.uuid4().hex[:6]
    home, restricted = f"team-{tag}", f"restricted-{tag}"
    async with process_stores(base):
        await _synced(ch_client, org, home)
        copy = await _mirrored_copy.install(
            org,
            home,
            "The mirrored checkout issue.",
            AccessList(owner="source-owner"),
            public_uri=ISSUE_BASE + "9",
        )
        await get_client().insert(
            "loom.document_facets",
            [
                facet_row(org, copy.mirror, copy.uri, "state", "closed"),
                facet_row(org, copy.mirror, copy.uri, "component", "api"),
            ],
        )
        await drain()
    writer = mint_test_token(org=org, namespaces=["*"], subject="issues-writer")
    namespace_of = {CHANGE: home, HIDDEN_CHANGE: restricted}
    for uri, ns in namespace_of.items():
        Tracker(base, org, ns, writer).ok(
            "knowledge.add", source_uri=uri, title=uri, content="The change to the checkout."
        )
    write_links(
        ch_client,
        org,
        *(
            Link(namespace_of[issue.fixed_by], issue.fixed_by, issue.fixed_by, ISSUE_BASE + n)
            for n, issue in ISSUES.items()
            if issue.fixed_by
        ),
    )
    reader = mint_test_token(org=org, namespaces=[home], roles=["viewer"], subject="issues-reader")
    owner = mint_test_token(
        org=org,
        namespaces=[home],
        roles=["viewer"],
        subject="source-owner",
        is_service_account=False,
        session_id=str(uuid.uuid4()),
    )
    return IssueWorld(Tracker(base, org, home, reader), writer, restricted, copy, owner)


async def _synced(ch_client: Any, org: str, ns: str) -> None:
    """The source SOURCE of `ns`, its facet profile applied, with each of ISSUES synced
    under its own date."""
    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo
    from server.knowledge.app import source_profile, source_sync
    from server.knowledge.domain.source_profile import SourceProfile
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import sources as sources_store
    from server.memory.domain.provenance import pipeline_actor
    from server.operations.base import Role
    from tests.integration._sources import seed_source

    seed_source(ch_client, org, ns, SOURCE, kind=ISSUE_KIND)
    src = await sources_store.get_source(org, ns, SOURCE)
    assert src is not None
    profile = SourceProfile.model_validate(
        {
            "facets": [
                {"id": f, "field": f, "type": "keyword", "rule": {"kind": "field", "path": f}}
                for f in ("state", "component")
            ]
        }
    )
    admin = AuthInfo(
        subject="ops@example.com",
        org=org,
        namespaces=(ns,),
        roles=(Role.ADMIN,),
        is_service_account=True,
    )
    token = current_auth_var.set(admin)
    try:
        await source_profile.apply(src, profile)
    finally:
        current_auth_var.reset(token)
    for n, issue in ISSUES.items():
        meta = {"state": issue.state, **({"component": issue.component} if issue.component else {})}
        with pipeline_actor(SYNC_WORKER_ACTOR):
            assert await source_sync.write_document(
                src,
                {
                    "id": n,
                    "name": f"Issue {n}",
                    "modifiedTime": f"2026-03-{issue.day:02d}T09:00:00+00:00",
                },
                ISSUE_BASE + n,
                f"Issue {n} of the checkout.",
                ingested_format="",
                extra_metadata=meta,
            )
