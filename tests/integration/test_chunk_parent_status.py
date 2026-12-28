"""Known-parent status filters exclude retired text beside live and session-only chunks."""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime

import pytest

from server.memory.app.retrieval.chunks import _chunk_parent_pred
from tests.integration._resources import unique_org
from tests.unit.test_memory_search_service import _q

ORG = unique_org("chunk-parent-status")
_BASE = {"active", "conflicted", "session-only", "point-write"}
_VECTOR = [1.0] + [0.0] * 3071


def _parent(ch, ns, key, status, *, user="reader", session="session"):
    columns = [
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "memory_key",
        "memory_type",
        "value",
        "status",
        "created_at",
    ]
    ch.insert(
        "loom.memory",
        [
            [
                ORG,
                ns,
                "writer",
                user,
                session,
                key,
                "semantic",
                '"parent text"',
                status,
                datetime(2020, 1, 1),
            ]
        ],
        column_names=columns,
    )


def _chunk(ch, ns, key, index, *, user="reader", session="session", content=None):
    content = content or key
    columns = [
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "chunk_index",
        "content_sha256",
        "content",
        "parent_memory_key",
        "embedding_model",
        "embedding_dim",
        "embedding",
    ]
    ch.insert(
        "loom.memory_chunks",
        [
            [
                ORG,
                ns,
                "writer",
                user,
                session,
                index,
                hashlib.sha256(content.encode()).hexdigest(),
                content,
                key,
                "fixture-model",
                len(_VECTOR),
                _VECTOR,
            ]
        ],
        column_names=columns,
    )


def _searchable(ch, ns, key, status, tags, *, user="reader"):
    """The vector row of a parent, which holds the tags the predicate tests."""
    row = {
        "org": ORG,
        "namespace": ns,
        "agent": "writer",
        "user_id": user,
        "session_id": "session",
        "memory_key": key,
        "memory_type": "semantic",
        "scope": "private",
        "content_excerpt": "parent text",
        "embedding_model": "fixture-model",
        "status": status,
        "tags": tags,
        "embedding_dim": len(_VECTOR),
        "embedding": _VECTOR,
        "memory_key_embedding_dim": len(_VECTOR),
        "memory_key_embedding": _VECTOR,
    }
    ch.insert("loom.memory_embeddings", [list(row.values())], column_names=list(row))


def _read(ch, ns, **options):
    q = _q(org=ORG, namespace=ns, agent="*", **options)

    def contents(chunks: str = "") -> set[str]:
        params = {"org": ORG, "ns": ns}
        pred = _chunk_parent_pred(q, params, chunks)
        return {
            r[0]
            for r in ch.query(
                "SELECT c.content FROM loom.memory_chunks AS c FINAL "
                "WHERE c.org = {org:String} AND c.namespace = {ns:String} " + pred,
                parameters=params,
            ).result_rows
        }

    whole = contents()
    # A statement that names its chunks reads their parents by key and excludes the same text.
    assert contents("chunk_index < 100") == whole
    return whole


@pytest.fixture
def parents(ch_client):
    ns = "parents-" + uuid.uuid4().hex
    for index, status in enumerate(
        ["active", "conflicted", "rejected", "superseded", "duplicate", "proposed", "tombstoned"]
    ):
        _parent(ch_client, ns, status, status)
        _chunk(ch_client, ns, status, index)
        _searchable(ch_client, ns, status, status, ["topic"])
    _chunk(ch_client, ns, "no-extracted-parent", 8, content="session-only")
    _chunk(ch_client, ns, "rejected", 0, session="memory.set:rejected", content="point-write")
    # Another identity's row cannot hide a live passage or revive rejected text.
    _parent(ch_client, ns, "active", "rejected", user="other-reader")
    _parent(ch_client, ns, "conflicted", "rejected", session="other-session")
    _parent(ch_client, ns, "rejected", "active", user="other-reader")
    return ns


def test_default_parent_status_keeps_populated_neighbours_and_session_evidence(ch_client, parents):
    assert _read(ch_client, parents) == _BASE


@pytest.mark.parametrize(
    "flag,status",
    [
        ("include_proposed", "proposed"),
        ("include_duplicates", "duplicate"),
        ("include_superseded", "superseded"),
    ],
)
def test_parent_status_opt_in_is_specific_to_the_requested_state(ch_client, parents, flag, status):
    assert _read(ch_client, parents, **{flag: True}) == _BASE | {status}


def test_hard_tags_require_a_matching_parent_and_still_exclude_retired_text(ch_client, parents):
    assert _read(ch_client, parents, tags=["topic"]) == {"active", "conflicted"}


def test_a_packs_repositories_leave_out_the_chunks_of_the_others(ch_client):
    """Fails when a chunk of another repository's memory takes a place in the leg's limit,
    or when a key another reader also holds loses the chunks a pack is served."""
    ns = "repositories-" + uuid.uuid4().hex
    here, elsewhere = "repo:0123abcdef", "repo:fedcba3210"
    parents = [
        ("ours", [here], "reader"),
        ("both", [elsewhere, here], "reader"),
        ("untagged", ["topic"], "reader"),
        ("theirs", [elsewhere], "reader"),
        ("shared-key", [elsewhere], "reader"),
        ("shared-key", [here], "other-reader"),
    ]
    for index, (key, tags, user) in enumerate(parents):
        _parent(ch_client, ns, key, "active", user=user)
        _searchable(ch_client, ns, key, "active", tags, user=user)
        _chunk(ch_client, ns, key, index, user=user)
    _chunk(ch_client, ns, "no-extracted-parent", 8, content="session-only")
    everything = {key for key, _, _ in parents} | {"session-only"}
    assert _read(ch_client, ns) == everything
    assert _read(ch_client, ns, repo_tags=(here,)) == everything - {"theirs"}


def test_a_read_without_private_notes_leaves_their_chunks_out(ch_client):
    """Fails when a passage of a long private note, a replaced or undecided one's included,
    is a candidate of a pack's search, or when the key of a note loses the chunks of a
    memory another reader holds under it."""
    ns = "notes-" + uuid.uuid4().hex
    note = ["private-to:payments"]
    rows = [
        ("memory", "active", ["topic"], "reader"),
        ("note", "active", note, "reader"),
        ("replaced-note", "superseded", note, "reader"),
        ("proposed-note", "proposed", note, "reader"),
        ("shared-key", "active", note, "reader"),
        ("shared-key", "active", [], "other-reader"),
        ("beside-a-replaced-memory", "active", note, "reader"),
        ("beside-a-replaced-memory", "superseded", [], "other-reader"),
        ("replaced-memory", "superseded", [], "reader"),
    ]
    for key, status, tags, user in rows:
        _parent(ch_client, ns, key, status, user=user)
        _searchable(ch_client, ns, key, status, tags, user=user)
    everything = {key for key, *_ in rows}
    for key in everything:  # as memory.set writes them: under a session of their own
        _chunk(ch_client, ns, key, 0, session=f"memory.set:{key}")
    _chunk(ch_client, ns, "no-extracted-parent", 8, content="session-only")
    everything.add("session-only")
    assert _read(ch_client, ns) == everything
    kept = {"memory", "shared-key", "replaced-memory", "session-only"}
    assert _read(ch_client, ns, private_tag="") == kept


@pytest.mark.parametrize("user,session", [("", "session"), ("reader", ""), ("", "")])
def test_explicit_blank_parent_identity_still_excludes_rejected_text(ch_client, user, session):
    ns = "blank-parent-" + uuid.uuid4().hex
    for index, status in enumerate(["active", "rejected"]):
        _parent(ch_client, ns, status, status, user=user, session=session)
        _chunk(ch_client, ns, status, index, user=user or "-", session=session or "-")
    assert _read(ch_client, ns) == {"active"}


def test_a_blank_chunk_identity_matches_its_dash_parent(ch_client):
    ns = "blank-chunk-" + uuid.uuid4().hex
    for index, status in enumerate(["active", "rejected"]):
        _parent(ch_client, ns, status, status, user="-", session="-")
        _chunk(ch_client, ns, status, index, user="", session="")
    assert _read(ch_client, ns) == {"active"}
