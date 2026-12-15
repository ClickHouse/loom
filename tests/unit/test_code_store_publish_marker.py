"""What a published marker says about a member (`store_publish.published_at_head`) and the
mark a publication leaves (`store_publish_mark`).

A member that holds no chunk rows has its newest version at 0, and a marker stamped for it
names top 0: that is a value, not a missing key. A marker with no `top` names nothing.
"""

from __future__ import annotations

import json

from server.code.app.index import store_publish
from tests.unit.test_code_store_publish_contract import (  # noqa: F401
    NS,
    ORG,
    _Batches,
    _repo,
    world,
)


async def test_a_member_with_no_chunks_stands_published_at_the_version_zero(
    world: _Batches,  # noqa: F811
) -> None:
    repo = _repo(0)
    repo.top = 0
    out = await store_publish.publish(ORG, NS, repo=repo, full=True)
    assert out.done is True and repo.marker() == {"commit": "c1", "top": 0}
    assert await store_publish.published_at_head(ORG, NS, repo=repo) is True
    repo.top = 7  # a chunk row written since
    assert await store_publish.published_at_head(ORG, NS, repo=repo) is False


async def test_a_marker_that_names_no_top_version_is_no_publication(
    world: _Batches,  # noqa: F811
) -> None:
    repo = _repo(0)
    repo.top = 0
    repo.state[store_publish.MARKER_KEY] = json.dumps({"commit": "c1"})
    assert await store_publish.published_at_head(ORG, NS, repo=repo) is False
    repo.state[store_publish.MARKER_KEY] = json.dumps({"commit": "c1", "top": None})
    assert await store_publish.published_at_head(ORG, NS, repo=repo) is False


async def test_the_mark_a_publication_leaves_is_never_before_the_epoch(
    world: _Batches,  # noqa: F811
    monkeypatch,
) -> None:
    monkeypatch.setattr(store_publish, "version_now", lambda: 5)
    repo = _repo(2)
    assert (await store_publish.publish(ORG, NS, repo=repo, full=True)).done is True
    assert int(repo.state[store_publish.MARK_KEY]) == 0
