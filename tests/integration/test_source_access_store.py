"""Checked-leg metadata reads keep org, source and current-head boundaries."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from tests.integration._resources import unique_org


async def test_group_snapshot_readback_and_erasure_are_scoped() -> None:
    """Fails when a membership row is read across an org, a mirror or a source, outlives
    its namespace's erasure, shows its members, or does not say whether it names the
    reader (comparing each member trimmed and lower-cased) and whether an over-cap row
    names every reader."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client, set_query_tag
    from server.core.naming import new_mirror_name
    from server.erasure.store.steps_ledgers import delete_group_members_by_namespace
    from server.knowledge.domain.group_cap import ALL_READERS, CAP_GROUP
    from server.knowledge.store import source_access as store

    ch = get_client()
    set_query_tag("test.source_access_group_store")
    org, other_org = unique_org("access-groups"), unique_org("other-access-groups")
    mirror, other_mirror = new_mirror_name(), new_mirror_name()
    sid, everyone_sid = str(uuid4()), str(uuid4())
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    lee, kim = frozenset({"lee@example.com"}), frozenset({"kim@example.com"})
    row = {
        "org": org,
        "namespace": mirror,
        "source_id": sid,
        "group": "team@example.com",
        "name": "documents",
        "members": [" Lee@Example.com"],
        "read_at": now,
        "deleted": False,
        "version": 1,
    }
    cap = {**row, "group": CAP_GROUP, "members": ["lee@example.com"]}
    every = {**cap, "source_id": everyone_sid, "members": [ALL_READERS]}

    def flags(rows: list[dict]) -> list[tuple[bool, bool]]:
        return [(bool(r["holds"]), bool(r["everyone"])) for r in rows]

    try:
        await ch.connect()
        await ch.insert(
            "loom.knowledge_group_members",
            [row, {**row, "org": other_org}, {**row, "namespace": other_mirror}, cap, every],
        )
        saved = await ch.query_all(
            "SELECT * FROM loom.knowledge_group_members FINAL WHERE org = {org:String} "
            "AND namespace = {ns:String} AND `group` != {cap:String}",
            {"org": org, "ns": mirror, "cap": CAP_GROUP},
        )
        assert saved == [row]
        team = [(mirror, sid, "team@example.com")]
        selected = await store.group_members(org, team, lee)
        assert [
            {k: r[k] for k in ("namespace", "source_id", "group", "read_at", "deleted")}
            for r in selected
        ] == [{k: row[k] for k in ("namespace", "source_id", "group", "read_at", "deleted")}]
        assert "members" not in selected[0]
        assert flags(selected) == [(True, False)]
        assert flags(await store.group_members(org, team, kim)) == [(False, False)]
        capped = [(mirror, sid, CAP_GROUP)]
        assert flags(await store.group_members(org, capped, lee)) == [(True, False)]
        assert flags(await store.group_members(org, capped, kim)) == [(False, False)]
        everyone = [(mirror, everyone_sid, CAP_GROUP)]
        assert flags(await store.group_members(org, everyone, kim)) == [(False, True)]
        missing = (mirror, str(uuid4()), "team@example.com")
        assert await store.group_members(org, [missing], lee) == []
        await delete_group_members_by_namespace(org, mirror)
        assert await store.group_members(org, team, lee) == []
        assert await store.group_members(other_org, team, lee) == selected
        assert await store.group_members(org, [(other_mirror, sid, "team@example.com")], lee) == [
            {**selected[0], "namespace": other_mirror}
        ]
    finally:
        await ch.disconnect()


async def test_the_over_cap_count_names_the_members_of_more_live_groups_than_the_cap() -> None:
    """Fails when the over-cap count names a member of no more of the source's live
    groups than the cap, counts a deleted group, the over-cap row or another source's
    groups, or passes its bound."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client, set_query_tag
    from server.core.naming import new_mirror_name
    from server.erasure.store.steps_ledgers import delete_group_members_by_namespace
    from server.knowledge.domain.group_cap import CAP_GROUP
    from server.knowledge.store import group_members

    ch = get_client()
    set_query_tag("test.source_access_group_cap")
    org, mirror, sid = unique_org("access-group-cap"), new_mirror_name(), str(uuid4())
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    lee, kim, ann = "lee@example.com", "kim@example.com", "ann@example.com"

    def row(group: str, members: list[str], **changed: object) -> dict[str, object]:
        return {
            "org": org,
            "namespace": mirror,
            "source_id": sid,
            "group": group,
            "name": "documents",
            "members": members,
            "read_at": now,
            "deleted": False,
            "version": 1,
            **changed,
        }

    other = str(uuid4())
    try:
        await ch.connect()
        await ch.insert(
            "loom.knowledge_group_members",
            [
                row("a@example.com", [lee, kim, ann]),
                row("b@example.com", [lee, ann]),
                row("c@example.com", [kim], deleted=True),
                row(CAP_GROUP, [kim]),
                row("a@example.com", [kim], source_id=other),
                row("b@example.com", [kim], source_id=other),
            ],
        )

        async def over(bound: int) -> list[str]:
            return await group_members.over_cap_members(org, mirror, sid, cap=1, bound=bound)

        assert await over(10) == [ann, lee]
        assert await over(1) == [ann]
        await delete_group_members_by_namespace(org, mirror)
    finally:
        await ch.disconnect()


async def test_chunk_hydration_reads_only_its_exact_live_admitted_key() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    import json

    from server.core.ch import get_client, set_query_tag
    from server.core.naming import new_mirror_name
    from server.knowledge.store import source_candidates as store

    ch = get_client()
    set_query_tag("test.source_chunk_hydration")
    org, mirror, uri = (
        unique_org("access-hydrate"),
        new_mirror_name(),
        "gdrive:file#" + str(uuid4()),
    )
    model = "synthetic-3072"
    row = {
        "org": org,
        "namespace": mirror,
        "source_uri": uri,
        "chunk_idx": 0,
        "doc_version": 10,
        "doc_superseded_at": None,
        "chunk_metadata": json.dumps({"revision": 0}),
        "content": "exact admitted content",
        "embedding_model": model,
        "embedding_dim": 3072,
        "embedding": [1.0] + [0.0] * 3071,
    }
    alternatives = [
        {"org": unique_org("other-access-hydrate")},
        {"namespace": new_mirror_name()},
        {"source_uri": uri + "other"},
        {"chunk_idx": 1},
        {"doc_version": 11},
        {"chunk_metadata": json.dumps({"revision": 1})},
        {"embedding_model": "different-model"},
        {"embedding_dim": 0},
        {"doc_superseded_at": datetime.now(UTC)},
    ]
    # The same exact row with a superseded marker is also excluded.
    try:
        await ch.connect()
        await ch.insert(
            "loom.chunks",
            [row, *[{**row, "content": "not admitted", **change} for change in alternatives]],
        )
        key = (mirror, uri, 0, 10, 0)
        selected = await store.chunks(org, model, [key])
        assert len(selected) == 1 and selected[0]["content"] == "exact admitted content"
        assert (
            tuple(
                selected[0][field]
                for field in ("namespace", "source_uri", "chunk_idx", "doc_version", "revision")
            )
            == key
        )
        await ch.insert(
            "loom.chunk_supersessions",
            [
                {
                    "org": org,
                    "namespace": mirror,
                    "source_uri": uri,
                    "embedding_model": model,
                    "doc_version": 10,
                    "superseded_at": datetime.now(UTC),
                }
            ],
        )
        assert await store.chunks(org, model, [key]) == []
    finally:
        await ch.disconnect()


async def test_pg_head_metadata_has_current_acl_and_recorded_chunks() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core import pg

    if not pg.enabled():
        pytest.skip("Postgres authority not selected")
    from server.core.ch import get_client, set_query_tag
    from server.core.naming import new_mirror_name
    from server.knowledge.domain.access_list import AccessList, to_json
    from server.knowledge.store import pg_documents
    from server.knowledge.store import source_access as store

    ch = get_client()
    set_query_tag("test.source_access_head_store")
    org, mirror, sid = unique_org("access-head"), new_mirror_name(), str(uuid4())
    uri = "gdrive:file#" + sid
    row = {
        "org": org,
        "namespace": mirror,
        "source_uri": uri,
        "doc_id": str(uuid4()),
        "content": "must not be fetched before admission",
        "title": "checked title",
        "metadata": "{}",
        "description": "not candidate metadata",
        "tags": ["source-id:" + sid],
        "version": 10,
        "revision": 0,
        "superseded_at": None,
        "ingested_at": datetime.now(UTC).replace(microsecond=0),
        "access_json": to_json(AccessList(emails=("lee@example.com",))),
    }
    try:
        await ch.connect()
        await pg_documents.commit([row], over={}, targets={uri: 1}, chunked={uri})
        narrowed = {**row, "version": 11, "access_json": to_json(AccessList())}
        await pg_documents.commit([narrowed], over={uri: 10}, targets={uri: 1})
        got = await store.heads(org, [(mirror, uri)])
        head = got[(mirror, uri)]
        assert head.serving.revision == head.serving.chunks_revision == 0
        assert head.serving.chunks_version == 10 and not head.serving.deleted
        assert head.row["version"] == 11 and head.row["access_json"] == narrowed["access_json"]
        assert not {"content", "description", "metadata"}.intersection(head.row)
        assert await store.heads(unique_org("other-access-head"), [(mirror, uri)]) == {}
        assert await store.heads(org, [(mirror, uri + "missing")]) == {}
    finally:
        try:
            await ch.disconnect()
        finally:
            await pg.close_pool()


async def test_coarse_access_keys_do_not_drop_strictly_admitted_permissions() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    import json

    from server.core.ch import get_client, set_query_tag
    from server.core.naming import new_mirror_name
    from server.knowledge.domain.access_list import allows, candidate_keys, from_json

    ch = get_client()
    set_query_tag("test.source_access_candidate_keys")
    org, mirror = unique_org("access-key"), new_mirror_name()
    permissions = [
        {"emails": ["  Lee@EXAMPLE.COM  "]},
        {"emails": ["\x1cLee@example.com\x1f"]},
        {"emails": ["\u2003Lee@example.com\u00a0"]},
        {"emails": ["K@example.com"]},
        {"domains": ["  EXAMPLE.COM  "]},
        {"domains": ["\u2003EXAMPLE.COM"]},
        {"owner": "alias-for-reader"},
        {"groups": ["group@example.com"]},
        {"anyone": True},
    ]
    rows = [
        {
            "org": org,
            "namespace": mirror,
            "source_uri": str(i),
            "doc_id": str(uuid4()),
            "access_json": json.dumps({"unread": False, **access}),
            "version": 1,
        }
        for i, access in enumerate(permissions)
    ]
    keys = candidate_keys(
        subject="reader",
        emails=frozenset({"lee@example.com", "k@example.com"}),
        domains=frozenset({"example.com"}),
    )
    assert all(
        allows(
            from_json(row["access_json"]),
            subject="reader",
            canonical_owner="reader",
            emails=frozenset({"lee@example.com", "k@example.com"}),
            domains=frozenset({"example.com"}),
            groups=frozenset({"group@example.com"}),
        )
        for row in rows
    )
    try:
        await ch.connect()
        await ch.insert("loom.documents", rows)
        admitted = await ch.query_all(
            "SELECT source_uri FROM loom.documents FINAL WHERE org = {org:String} "
            "AND namespace = {ns:String} AND hasAny(access_keys, {keys:Array(String)}) "
            "ORDER BY source_uri LIMIT 100",
            {"org": org, "ns": mirror, "keys": keys},
        )
        assert admitted == [{"source_uri": str(i)} for i in range(len(permissions))]
        anyone = await ch.query_all(
            "SELECT source_uri FROM loom.documents FINAL WHERE org = {org:String} "
            "AND namespace = {ns:String} AND hasAny(access_keys, ['anyone']) LIMIT 100",
            {"org": org, "ns": mirror},
        )
        assert anyone == [{"source_uri": "8"}]
    finally:
        await ch.disconnect()


async def test_python_access_keys_equal_the_materialized_column() -> None:
    """Fails when `access_list.access_keys` answers other keys, or another order, than the
    MATERIALIZED `access_keys` column of a row stored with `to_json` of the same list."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client, set_query_tag
    from server.core.naming import new_mirror_name
    from server.knowledge.domain.access_list import AccessList, access_keys, to_json

    ch = get_client()
    set_query_tag("test.source_access_keys_parity")
    org, mirror = unique_org("access-key-parity"), new_mirror_name()
    lists = [
        AccessList(unread=False),
        AccessList(unread=False, owner="owner-subject"),
        AccessList(unread=False, groups=("team@example.com", "ops@example.com")),
        AccessList(unread=False, anyone=True),
        AccessList(unread=False, emails=("Ana@EXAMPLE.com", "ben@example.com")),
        AccessList(unread=False, emails=(" \tAna@example.com \n", "\x1cben@example.com\x1f")),
        AccessList(unread=False, emails=("zoë@example.com",)),
        AccessList(unread=False, domains=("bücher.example",)),
        AccessList(unread=False, emails=("ana@example.com", "ANA@example.com", " ana@example.com")),
        AccessList(unread=False, domains=("Example.COM", "example.com")),
        AccessList(
            unread=False,
            emails=("ana@example.com",),
            groups=("team@example.com",),
            domains=("example.com",),
            owner="owner-subject",
            anyone=True,
        ),
        AccessList(
            unread=False, emails=("ana@example.com",), checked_at="2030-01-02T03:04:05+00:00"
        ),
        # The class changes who finds the copy, never its keys.
        AccessList(unread=False, domains=("example.com",), discoverability="public"),
    ]
    rows = [
        {
            "org": org,
            "namespace": mirror,
            "source_uri": f"doc:{i:02d}",
            "doc_id": str(uuid4()),
            "access_json": to_json(access),
            "version": 1,
        }
        for i, access in enumerate(lists)
    ]
    try:
        await ch.connect()
        await ch.insert("loom.documents", rows)
        stored = await ch.query_all(
            "SELECT source_uri, access_keys FROM loom.documents FINAL WHERE org = {org:String} "
            "AND namespace = {ns:String} ORDER BY source_uri LIMIT 100",
            {"org": org, "ns": mirror},
        )
        assert [list(row["access_keys"]) for row in stored] == [access_keys(a) for a in lists]
    finally:
        await ch.disconnect()


async def test_both_chunk_frequency_views_exclude_private_namespaces() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client, set_query_tag
    from server.core.naming import new_mirror_name

    ch = get_client()
    set_query_tag("test.source_access_term_frequency")
    org, mirror = unique_org("access-freq"), new_mirror_name()
    row = {
        "org": org,
        "namespace": mirror,
        "source_uri": "gdrive:synthetic",
        "chunk_idx": 0,
        "content": "privatetexttoken",
        "context": "privatecontexttoken",
        "doc_version": 1,
        "embedding": [1.0] + [0.0] * 3071,
        "embedding_model": "synthetic-3072",
        "embedding_dim": 3072,
    }
    try:
        await ch.connect()
        await ch.insert("loom.chunks", [row, {**row, "namespace": "docs"}])
        found = await ch.query_all(
            "SELECT namespace, term, uniqExactMerge(df_state) AS df "
            "FROM loom.chunk_term_freq WHERE org = {org:String} "
            "GROUP BY namespace, term ORDER BY namespace, term LIMIT 100",
            {"org": org},
        )
        assert found == [
            {"namespace": "docs", "term": "privatecontexttoken", "df": 1},
            {"namespace": "docs", "term": "privatetexttoken", "df": 1},
        ]
        from server.memory.store.term_freq import rebuild

        await rebuild(ch, org=org, namespace="docs", planes=("knowledge",))
        ordinary = await ch.query_all(
            "SELECT namespace, term, uniqExactMerge(df_state) AS df "
            "FROM loom.chunk_term_freq WHERE org = {org:String} "
            "GROUP BY namespace, term ORDER BY namespace, term LIMIT 100",
            {"org": org},
        )
        assert ordinary == found
        await rebuild(ch, org=org, namespace=mirror, planes=("knowledge",))
        rebuilt = await ch.query_all(
            "SELECT term FROM loom.chunk_term_freq WHERE org = {org:String} "
            "AND namespace = {ns:String} LIMIT 100",
            {"org": org, "ns": mirror},
        )
        assert rebuilt == []
    finally:
        await ch.disconnect()


@pytest.mark.parametrize("leg", ["semantic", "lexical", "keys"])
async def test_discovery_stream_projects_metadata_and_only_ch_uses_acl_keys(leg) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    import json

    from server.core import pg
    from server.core.ch import get_client, set_query_tag
    from server.core.naming import new_mirror_name
    from server.knowledge.app.search import HybridSearchQuery, _common_where
    from server.knowledge.domain.access_list import AccessList, to_json
    from server.knowledge.store import source_candidates as store

    ch = get_client()
    set_query_tag("test.source_candidate_stream")
    org, mirror, sid = unique_org("access-stream"), new_mirror_name(), str(uuid4())
    uris = ["gdrive:allowed#" + sid, "gdrive:denied#" + sid]
    vector = [1.0] + [0.0] * 3071
    docs = [
        {
            "org": org,
            "namespace": mirror,
            "source_uri": uri,
            "doc_id": str(uuid4()),
            "version": 1,
            "access_json": to_json(AccessList(anyone=(i == 0))),
        }
        for i, uri in enumerate(uris)
    ]
    chunks = [
        {
            "org": org,
            "namespace": mirror,
            "source_uri": uri,
            "chunk_idx": 0,
            "content": "candidateonlytoken",
            "context": "private content context",
            "doc_version": 1,
            "chunk_metadata": json.dumps({"revision": 0}),
            "tags": ["source-id:" + sid],
            "embedding": vector,
            "embedding_model": "synthetic-3072",
            "embedding_dim": 3072,
            "keys": ["object"],
        }
        for uri in uris
    ]
    try:
        await ch.connect()
        await ch.insert("loom.documents", docs)
        await ch.insert("loom.chunks", chunks)
        where, params = await _common_where(
            HybridSearchQuery(org, (mirror,), "synthetic-3072", vector, 1)
        )
        params.update(toks=["candidateonlytoken"], keys=["object"])
        sql, params = store.statement(
            where, params, leg=leg, access_keys=None if pg.enabled() else ["anyone"]
        )
        async with store.candidates(sql, params) as stream:
            rows = [row async for row in stream]
        assert {r["source_uri"] for r in rows} == set(uris if pg.enabled() else uris[:1])
        assert all(
            set(r)
            == {
                "namespace",
                "source_uri",
                "chunk_idx",
                "doc_version",
                "revision",
                "distance",
                "lexical",
                "matched",
            }
            for r in rows
        )
        assert all(int(r["doc_version"]) == 1 and int(r["revision"]) == 0 for r in rows)
    finally:
        await ch.disconnect()


async def test_a_sources_recheck_age_is_read_only_when_written_as_a_whole_number() -> None:
    """The read plan's registration read, under the deployment's authority: a row's recheck
    age is the whole number its options hold, and 0 for none, for options that do not
    parse and for a value written another way, as `sources.recheck_after` reads it. Each
    row names its kind, which the recheck's reader is looked up by."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core import pg
    from server.core.ch import get_client, set_query_tag
    from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
    from server.knowledge.store import source_access as store
    from server.knowledge.store import sources

    ch = get_client()
    set_query_tag("test.source_access_recheck_age")
    org = unique_org("access-recheck-age")
    stored = {
        "set": '{"recheck_after_s":60}',
        "unset": "{}",
        "fraction": '{"recheck_after_s":60.5}',
        "decimal": '{"recheck_after_s":60.0}',
        "exponent": '{"recheck_after_s":1e2}',
        "text": '{"recheck_after_s":"60"}',
        "flag": '{"recheck_after_s":true}',
        "unparsed": "not json",
    }
    try:
        await ch.connect()
        for name, options in stored.items():
            src = KnowledgeSource(
                org=org,
                namespace="docs",
                name=name,
                kind="gdrive",
                source_id=str(uuid4()),
                access=MIRRORED_ACCESS,
            )
            await sources._insert(
                src, {**sources._raw_columns(src), "options_json": options}, ch=None
            )
        rows = await store.active_sources(org, ["docs"])
        assert {r["name"]: (r["recheck_after_s"], r["source_kind"]) for r in rows} == {
            name: (60 if name == "set" else 0, "gdrive") for name in stored
        }
    finally:
        try:
            await ch.disconnect()
        finally:
            if pg.enabled():
                await pg.close_pool()
