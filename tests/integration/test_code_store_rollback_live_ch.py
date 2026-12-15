"""The rollback past the store build: what an older build reads, and the procedure that
makes it read every branch.

A shared-only branch (unpinned, `store_member` = 1) keeps no chunk row under its own
name: its member rows name rows of the store. A build that does not read stores answers
plain SQL on the namespace, which is empty; `code.repo.pin` copies the rows the member
names into the namespace and clears the flag, so the same read returns the branch. The
walk lists the shared-only branches, pins each, and reads as the older build does.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.code.app.index.store_control.keeper import fleet as store_fleet
from server.code.app.index.store_control.keeper import pin as store_pin
from server.code.domain.index import stores
from server.code.store.index import content_store
from server.settings import settings
from tests.integration import _store_fleet_fakes as fleet_fakes
from tests.integration import _store_world as sw
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

# The listing of docs/architecture/rolling-upgrades.md (rule 269): the shared-only branches,
# from the membership registry. The `store_member` flag is no list: an operator-configured
# branch has no `code_repos` row to carry it, and a `set_access` write resets it.
LISTING = (
    "SELECT JSONExtractString(body, 'org') AS org, m.1 AS namespace FROM loom.control_state"
    " ARRAY JOIN JSONExtractKeysAndValuesRaw(body, 'members') AS m "
    "WHERE startsWith(key, 'code_store/') AND JSONExtractBool(m.2, 'active') AND JSONExtractString(m.2, 'store') != '' AND JSONExtractUInt(m.2, 'pinned') = 0"
)
SHARED_ONLY = LISTING + " AND JSONExtractString(body, 'org') = {o:String} ORDER BY namespace"
FLAG_LISTING = (
    "SELECT org, namespace FROM loom.code_repos FINAL WHERE active AND store_member = 1"
    " AND org = {o:String} ORDER BY namespace"
)
# What a build that does not read stores asks of a namespace: its own chunk rows.
OLDER_BUILD_READ = (
    "SELECT path, scope, content_hash, start_line, end_line, kind, content"
    " FROM loom.code_chunks FINAL WHERE org = {o:String} AND namespace = {n:String}"
    " AND tombstoned_at IS NULL ORDER BY path, scope, content_hash, start_line"
)
# What the vector leg of a build that does not read stores asks of a namespace: its own
# chunks that carry a vector of the model's width.
OLDER_BUILD_VECTORS = (
    "SELECT chunk_id FROM loom.code_chunks FINAL WHERE org = {o:String}"
    " AND namespace = {n:String} AND tombstoned_at IS NULL AND embedding_dim > 0"
    " AND length(embedding) = {dim:UInt32}"
)


@pytest.fixture
async def world(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[sw.World]:
    async def eligible(_org: str, _ns: str) -> bool:
        return True

    monkeypatch.setattr(content_store, "member_eligible", eligible)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_store_intent_grace_seconds", 0)
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(True))
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    try:
        yield await sw.build(unique_org("store-rollback"), 2)
    finally:
        sw.reset()


async def _register_shared_only(w: sw.World, only: list[str] | None = None) -> None:
    """The registry row a member that shares its store carries: `store_member` set."""
    for ns in only if only is not None else w.members:
        await w.ch.execute(
            "INSERT INTO loom.code_repos (org, namespace, repo, git_remote, git_branch, active,"
            " store_member) SELECT {o:String}, {n:String}, 'acme/widgets',"
            " 'https://forge.example/acme/widgets.git', {n:String}, true, 1",
            {"o": w.org, "n": ns},
        )


# The same listing where the documents are Postgres rows (the Postgres authority).
SHARED_ONLY_PG = (
    "SELECT m.key AS namespace FROM loom.control_state s, jsonb_each(s.body -> 'members') AS m"
    " WHERE starts_with(s.key, 'code_store/') AND s.body ->> 'org' = $1"
    " AND (m.value ->> 'active')::boolean AND coalesce(m.value ->> 'store', '') != ''"
    " AND coalesce((m.value ->> 'pinned')::int, 0) = 0 ORDER BY m.key"
)


async def _shared_only(w: sw.World) -> list[str]:
    from server.core import pg

    if pg.enabled():
        return [str(r["namespace"]) for r in await pg.fetch(SHARED_ONLY_PG, w.org)]
    rows = await w.ch.query_all(SHARED_ONLY, {"o": w.org})
    return [str(r["namespace"]) for r in rows]


async def _older_build_sees(w: sw.World, ns: str) -> list[tuple[Any, ...]]:
    rows = await w.ch.query_all(OLDER_BUILD_READ, {"o": w.org, "n": ns})
    return [tuple(r.values()) for r in rows]


async def _through_the_store(w: sw.World, ns: str) -> list[tuple[Any, ...]]:
    """The branch's chunks as this build reads them: through its member rows."""
    src = await content_store.chunk_source(w.org, ns)
    assert src.shared
    rows = await w.ch.query_all(
        *src.bind(OLDER_BUILD_READ, {"o": w.org, "n": ns}),
    )
    return [tuple(r.values()) for r in rows]


async def _older_build_ids(w: sw.World, query: str, ns: str) -> set[str]:
    rows = await w.ch.query_all(query, {"o": w.org, "n": ns, "dim": int(settings.embedding_dim)})
    return {str(r["chunk_id"]) for r in rows}


def test_the_documented_listing_is_the_one_the_walk_runs() -> None:
    from pathlib import Path

    doc = (Path(__file__).parents[2] / "docs/architecture/rolling-upgrades.md").read_text()
    assert " ".join(LISTING.split()) in " ".join(doc.split())


async def test_the_listing_names_an_operator_configured_shared_branch_the_flag_misses(
    world: sw.World,
) -> None:
    """An operator-configured branch has no `code_repos` row, so it carries no
    `store_member` flag, and once unpinned it keeps no chunk row of its own: a listing by the
    flag leaves it for the rollback to serve empty. The membership registry names it, and
    pinning it makes an older build read it."""
    w = world
    configured = w.members[1]
    await _register_shared_only(w, only=[w.members[0]])
    flagged = [str(r["namespace"]) for r in await w.ch.query_all(FLAG_LISTING, {"o": w.org})]
    assert flagged == [w.members[0]], "the flag lists the registered branch only"
    assert await _shared_only(w) == sorted(w.members)
    assert await _older_build_sees(w, configured) == []

    for ns in await _shared_only(w):
        assert await store_pin.pin(w.org, ns, repo=w.repo) == "pinned"

    assert await _shared_only(w) == []
    assert await _older_build_sees(w, configured) != []


async def test_an_older_build_reads_a_pinned_branchs_vectors(world: sw.World) -> None:
    """The text is not all the rollback hands back: the vector an older build's vector leg
    searches by comes with it, one for each chunk the member names."""
    w = world
    await _register_shared_only(w)
    ns = w.members[0]
    named = await sw.named_ids(w, ns)
    assert named
    assert await _older_build_ids(w, OLDER_BUILD_VECTORS, ns) == set()

    assert await store_pin.pin(w.org, ns, repo=w.repo) == "pinned"

    assert await _older_build_ids(w, OLDER_BUILD_VECTORS, ns) == named


async def test_pinning_every_shared_only_branch_lets_an_older_build_read_them(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    await _register_shared_only(w)
    assert await _shared_only(w) == sorted(w.members)

    wanted: dict[str, list[tuple[Any, ...]]] = {}
    for ns in w.members:
        wanted[ns] = await _through_the_store(w, ns)
        assert wanted[ns]
        # An older build reads the namespace's own partition, which holds no chunk.
        assert await _older_build_sees(w, ns) == []
    store_before = await sw.store_ids(w)
    named_before = {ns: await sw.named_ids(w, ns) for ns in w.members}
    reads_before = {ns: await sw.reads(w, ns, monkeypatch) for ns in w.members}

    for ns in await _shared_only(w):
        assert await store_pin.pin(w.org, ns, repo=w.repo) == "pinned"

    assert await _shared_only(w) == []
    for ns in w.members:
        # The older build's read now returns the branch, row for row what this build reads.
        assert await _older_build_sees(w, ns) == wanted[ns]
        assert stores.is_pinned(w.org, ns)
        assert await sw.reads(w, ns, monkeypatch) == reads_before[ns]
        # The store rows and the member rows are untouched: rolling forward again reads the
        # same branch, and the sweep still sees who names what.
        assert await sw.named_ids(w, ns) == named_before[ns]
    assert await sw.store_ids(w) == store_before


async def test_a_branch_pinned_after_the_first_is_the_only_one_an_older_build_reads(
    world: sw.World,
) -> None:
    """The procedure is per branch: a branch left shared-only stays empty to the older
    build, and the listing still names it."""
    w = world
    await _register_shared_only(w)
    pinned, left = w.members
    await store_pin.pin(w.org, pinned, repo=w.repo)

    assert await _shared_only(w) == [left]
    assert await _older_build_sees(w, pinned) != []
    assert await _older_build_sees(w, left) == []
