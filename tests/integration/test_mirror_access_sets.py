"""The access sets of an access mirror on a real ClickHouse
(`server/core/vectors/index/access_sets.py`, `server/knowledge/store/access_sets.py`), and
the mirror scope of `knowledge.vector_search_set` and `knowledge.vector_search_status`
through the server.

A defect these fail on: a reader whose keys meet a set that is not among their ranges,
or one whose keys meet none that is; a ranged read that serves a copy row of a set the
reader does not hold, or one of a set a reader whose keys meet no set reads; a moved
document whose copy rows stay in their old set or are read twice; a set count that
misses its rows; a mirror counted while a copy row's set has no row; a turn's audit
that leaves a lost re-stamp in its old set or a copy row's set without its row, or
reads another source's copies; a set row that holds an access key rather than its
hash; a namespace erasure that leaves a mirror's set; a set on the mirror scope that
answers anything but its refusal or writes a row; a status that names the mirror
itself, or shows a viewer its rows or refusals; and a caller with no role on the owner
told more than of a namespace that does not exist.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.core.naming import new_mirror_name
from tests.integration import _in_process
from tests.integration._resources import unique_org

ANA, BO = "e:ana@example.com", "e:bo@example.com"
_COMMITTED = {"async_insert": 0, "wait_for_async_insert": 1}


async def _copy_rows(org: str, mirror: str, by_uri: dict[str, int]) -> list[dict[str, Any]]:
    """One copy row of each address, in the set `by_uri` gives it, embedded by the
    deployment's embedder at the width its copy declares."""
    from server.embedding import get_embedder
    from server.knowledge.domain import vector_copy

    embedder = get_embedder()
    assert embedder.model_name.startswith("fake-"), "This test uses only fake embeddings"
    chunks = []
    for i, uri in enumerate(by_uri):
        vector = await embedder.embed(f"access set copy {uri}")
        chunks.append(
            {
                "org": org,
                "namespace": mirror,
                "source_uri": uri,
                "chunk_idx": 0,
                "doc_version": 1,
                "embedding_model": embedder.model_name,
                "embedding_dim": len(vector),
                "embedding": vector,
                "agent": "-",
                "user_id": "-",
                "session_id": "-",
                "embed_input_sha256": f"sha{i}",
                "created_at": datetime.now(UTC).replace(tzinfo=None, microsecond=0),
            }
        )
    sets = {(org, mirror, uri): set_id for uri, set_id in by_uri.items()}
    return vector_copy.copy_rows(chunks, sets=sets)


async def test_a_readers_sets_are_the_key_ranges_it_reads_and_a_move_keeps_one_copy() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client
    from server.core.vectors.index import access_sets
    from server.embedding import get_embedder
    from server.knowledge.store import access_sets as store
    from server.knowledge.store import vector_copy as copy_repo

    org, mirror = unique_org("access-sets"), new_mirror_name()
    ana_only, both = [ANA], [ANA, BO]
    a_id, both_id = access_sets.access_set_id(ana_only), access_sets.access_set_id(both)
    model = get_embedder().model_name
    async with _in_process.stores():
        ch = get_client()
        rows = await _copy_rows(
            org, mirror, {"doc://a#s1": a_id, "doc://b#s1": both_id, "doc://c#s1": 0}
        )
        await store.ensure(org, mirror, {a_id: ana_only, both_id: both}, ch=ch)
        await copy_repo.insert_copy_rows(rows)
        await store.refresh(org, mirror, model=model, ch=ch)

        found = await access_sets.reader_sets(org, [mirror], [BO], ch=ch)
        assert found[mirror].set_ids == (0, both_id)

        # Three rows are past any cut, so the search would read the whole mirror: the
        # ranges themselves are read here.
        where = ["org = {org:String}", "namespace IN {nss:Array(String)}"]
        params = {"org": org, "nss": [mirror], "q": await get_embedder().embed("access set")}
        read = await copy_repo.set_candidates(
            where,
            params,
            ranges=[(mirror, s) for s in found[mirror].set_ids],
            source_ids=["s1"],
            count=10,
            ch=ch,
        )
        assert sorted(r["source_uri"] for r in read) == ["doc://b#s1", "doc://c#s1"]

        # A reader whose keys meet no set reads set 0 alone: the rows no writer stamped.
        none = await access_sets.reader_sets(org, [mirror], ["e:cy@example.com"], ch=ch)
        assert none[mirror].set_ids == (0,)
        read = await copy_repo.set_candidates(
            where,
            params,
            ranges=[(mirror, s) for s in none[mirror].set_ids],
            source_ids=["s1"],
            count=10,
            ch=ch,
        )
        assert [r["source_uri"] for r in read] == ["doc://c#s1"]

        # Ana's list changes to Bo's and Ana's: the copy row of `doc://a` moves.
        moved = store.Move({0, a_id}, both_id, version=1)  # the copy rows' version
        await store.restamp(org, mirror, {"doc://a#s1": moved}, ch=ch)
        await store.refresh(org, mirror, model=model, ch=ch)
        counted = await ch.query_all(
            "SELECT set_id, argMax(rows, version) AS rows FROM loom.vector_access_sets "
            "WHERE org = {org:String} AND namespace = {ns:String} GROUP BY set_id",
            {"org": org, "ns": mirror},
        )
        assert {int(r["set_id"]): int(r["rows"]) for r in counted}[both_id] == 2
        held = await ch.query_all(
            "SELECT set_id FROM loom.chunk_ivf WHERE org = {org:String} "
            "AND namespace = {ns:String} AND source_uri = 'doc://a#s1'",
            {"org": org, "ns": mirror},
        )
        assert [int(r["set_id"]) for r in held] == [both_id]


async def test_a_copy_row_whose_set_has_no_row_keeps_the_mirror_uncounted() -> None:
    """The count's join of the set rows and the copy rows tells a copy row's set with no
    row (`unlisted`), so the mirror gets no row of set 0, and a reader reads it whole,
    until the set has its row."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import decision_settings, get_client
    from server.core.vectors.index import access_sets
    from server.embedding import get_embedder
    from server.knowledge.store import access_sets as store
    from server.knowledge.store import vector_copy as copy_repo

    org, mirror = unique_org("access-sets-unlisted"), new_mirror_name()
    a_id, model = access_sets.access_set_id([ANA]), get_embedder().model_name
    async with _in_process.stores():
        ch = get_client()
        await copy_repo.insert_copy_rows(
            await _copy_rows(org, mirror, {"doc://a#s1": a_id, "doc://c#s1": 0})
        )
        params = {"org": org, "ns": mirror, "model": model, "grace_ns": 0}
        [state] = await ch.query_all(store.SET_STATE, params, settings=decision_settings())
        assert (int(state["unlisted"]), int(state["counted"]), int(state["changed"])) == (1, 0, 0)
        await store.refresh(org, mirror, model=model, ch=ch)
        assert (await access_sets.reader_sets(org, [mirror], [ANA], ch=ch))[mirror] == (
            access_sets.WHOLE
        )

        await store.ensure(org, mirror, {a_id: [ANA]}, ch=ch)
        await store.refresh(org, mirror, model=model, ch=ch)
        counted = await ch.query_all(
            "SELECT set_id, argMax(rows, version) AS rows FROM loom.vector_access_sets "
            "WHERE org = {org:String} AND namespace = {ns:String} GROUP BY set_id",
            {"org": org, "ns": mirror},
        )
        assert {int(r["set_id"]): int(r["rows"]) for r in counted} == {0: 1, a_id: 1}
        found = await access_sets.reader_sets(org, [mirror], [ANA], ch=ch)
        assert found[mirror].set_ids == (0, a_id)


async def test_a_turns_audit_moves_a_lost_restamp_and_writes_a_missing_set_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two documents of one source whose lists are Bo's: one's copy row is still in Ana's
    set, a re-stamp lost after its list was written; the other's holds Bo's set, which
    has no row. Another source's copy row in Ana's set is not this turn's to move."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client
    from server.core.vectors.index import access_sets
    from server.knowledge.app import mirror_access_sets
    from server.knowledge.domain import access_list
    from server.knowledge.store import access_sets as store
    from server.knowledge.store import documents as documents_repo
    from server.knowledge.store import vector_copy as copy_repo

    async def kept() -> bool:
        return True  # every process of the deployment runs the sets' migration

    monkeypatch.setattr(mirror_access_sets, "kept", kept)
    org, mirror = unique_org("access-sets-audit"), new_mirror_name()
    ana = access_list.to_json(access_list.AccessList(emails=("ana@example.com",)))
    bo = access_list.to_json(access_list.AccessList(emails=("bo@example.com",)))
    (ana_id, ana_keys), (bo_id, _) = mirror_access_sets.set_of(ana), mirror_access_sets.set_of(bo)
    moved, listed, other = "doc://moved#s1", "doc://listed#s1", "doc://other#s2"
    async with _in_process.stores():
        ch = get_client()
        rows = [
            documents_repo.build_document_row(
                prior=None,
                org=org,
                namespace=mirror,
                source_uri=uri,
                title="Plan",
                content="The plan.",
                version=documents_repo.version_past(),
                access_json=bo,
            )
            for uri in (moved, listed, other)
        ]
        await ch.insert("loom.documents", [dict(r) for r in rows], settings=_COMMITTED)
        await store.ensure(org, mirror, {ana_id: ana_keys}, ch=ch)
        sets = {moved: ana_id, listed: bo_id, other: ana_id}
        await copy_repo.insert_copy_rows(await _copy_rows(org, mirror, sets))

        await mirror_access_sets.upkeep(org, mirror, "s1")

        held = await ch.query_all(
            "SELECT source_uri, set_id FROM loom.chunk_ivf WHERE org = {org:String} "
            "AND namespace = {ns:String} ORDER BY source_uri",
            {"org": org, "ns": mirror},
        )
        assert [(r["source_uri"], int(r["set_id"])) for r in held] == [
            (listed, bo_id),
            (moved, bo_id),
            (other, ana_id),
        ]
        found = await access_sets.reader_sets(org, [mirror], ["e:bo@example.com"], ch=ch)
        assert found[mirror].set_ids == (0, bo_id)


async def test_a_set_row_names_no_one_and_a_namespace_erasure_deletes_it() -> None:
    """A set row holds the hashes of its keys, which a reader's own keys meet, and no
    address; the namespace erasure's delete takes the mirror's sets, so a reader reads
    the mirror whole again."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client
    from server.core.vectors.index import access_sets
    from server.embedding import get_embedder
    from server.erasure.store import mutations
    from server.erasure.store import steps_access_sets as steps
    from server.knowledge.store import access_sets as store

    org, mirror = unique_org("access-sets-erasure"), new_mirror_name()
    both = [ANA, BO]
    both_id = access_sets.access_set_id(both)
    async with _in_process.stores():
        ch = get_client()
        await store.ensure(org, mirror, {both_id: both})
        # Counted, so a reader reads the mirror's ranges.
        await store.refresh(org, mirror, model=get_embedder().model_name, ch=ch)
        held = await ch.query_all(
            "SELECT set_id, key_hashes FROM loom.vector_access_sets FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} ORDER BY set_id",
            {"org": org, "ns": mirror},
        )
        assert [(int(r["set_id"]), [int(h) for h in r["key_hashes"]]) for r in held] == [
            (0, []),
            (both_id, access_sets.key_hashes(both)),
        ]
        assert (await access_sets.reader_sets(org, [mirror], [BO]))[mirror].set_ids == (
            0,
            both_id,
        )

        with mutations.saga_scope("access-sets-erasure"):
            assert await steps.delete_access_sets_by_namespace(org, mirror) == 2
        found = await access_sets.reader_sets(org, [mirror], [BO])
        assert found[mirror] is access_sets.WHOLE


async def test_the_mirror_scope_takes_no_method_and_its_status_names_no_mirror(
    control_plane_url: str, mint_test_token: Any
) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.knowledge.store import mirrors

    org, owner, mirror = unique_org("mirror-scope"), "team", new_mirror_name()
    async with _in_process.stores():
        await mirrors.add_mirror(org, owner, mirror)
    token = mint_test_token(org=org, namespaces=[owner], roles=["admin"])
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30, headers=headers) as c:

        async def vector_set(namespace: str, method: str) -> httpx.Response:
            body = {"org": org, "namespace": namespace, "scope": "mirror", "method": method}
            return await c.post("/v1/knowledge.vector_search_set", json=body)

        for method, reason in (("hnsw", "mirror_remedy"), ("exact", "scope_not_settable")):
            refused = await vector_set(owner, method)
            assert refused.status_code == 422, refused.text[:300]
            assert refused.json()["detail"]["reason"] == reason, refused.text[:300]
        named = await vector_set(mirror, "hnsw")  # the mirror's own name is refused
        assert named.status_code == 403, named.text[:300]

        status = await c.post(
            "/v1/knowledge.vector_search_status",
            json={"org": org, "namespace": owner, "vector_class": "documents"},
        )
        assert status.status_code == 200, status.text[:300]
        [documents] = status.json()["classes"]
        row = next(s for s in documents["scopes"] if s["scope"] == "mirror")
        assert (row["configured"], row["serving"], row["reason"]) == (
            "codes_first",
            "codes_first",
            "mirror_remedy",
        )
        assert mirror not in status.text

    # A viewer of the owner reads the row without its rows or refusals; a caller with no
    # role on the owner gets the answer of a namespace that does not exist.
    viewer = mint_test_token(org=org, namespaces=[owner], roles=["viewer"])
    outsider = mint_test_token(org=org, namespaces=[f"{owner}-b"], roles=["admin"])
    asked = {"org": org, "namespace": owner, "vector_class": "documents"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        read = await c.post(
            "/v1/knowledge.vector_search_status",
            json=asked,
            headers={"Authorization": f"Bearer {viewer}"},
        )
        assert read.status_code == 200, read.text[:300]
        [documents] = read.json()["classes"]
        row = next(s for s in documents["scopes"] if s["scope"] == "mirror")
        assert (row["configured"], row["reason"]) == ("codes_first", "mirror_remedy")
        assert row.get("rows") is None and not row.get("refused"), read.text[:300]
        assert mirror not in read.text

        outside = {"Authorization": f"Bearer {outsider}"}
        for op, body in (
            ("knowledge.vector_search_status", {}),
            ("knowledge.vector_search_set", {"scope": "mirror", "method": "hnsw"}),
        ):
            refused = await c.post(f"/v1/{op}", json={**asked, **body}, headers=outside)
            absent = await c.post(
                f"/v1/{op}",
                json={**asked, **body, "namespace": f"{owner}-none"},
                headers=outside,
            )
            assert refused.status_code == absent.status_code == 403, (op, refused.text[:300])
            assert refused.json()["detail"]["code"] == absent.json()["detail"]["code"]
            assert "mirror_remedy" not in refused.text and mirror not in refused.text, op
