"""memory.export_evidence serves a typed link, a chunk and a digest only beside the rows they
name: a link with an end at a key the caller reads no row of is left out, and so is a chunk
whose parent key the caller reads no row of, or one of whose writer's rows of that key the
caller does not read, even while another user's row of the key is read; a chunk names only
the linked keys the caller reads a row of, and a digest any of whose source rows the
caller's label scope leaves out is left out, as is a link to the session of a digest the
export does not serve, unless a live row holds that `summary:` key. A key is hidden when a
live row of the namespace or of its derived shadow holds it and the request's label scope
admits none of those rows, and a writer's key is withheld when it leaves out any of that
writer's rows of it; a key no live row holds (a digest, a deleted row) is neither. The
export reads the whole namespace: a request bound below it is refused before any read."""

from __future__ import annotations

from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import label_scope
from server.core.errors import AuthInsufficientError
from server.identity.domain.read_scope import ReadFilters, read_filters_bound
from server.memory.api.models_evidence_transfer import MemoryExportEvidenceInput
from server.memory.app import chunk_links, evidence_transfer
from server.memory.store import HiddenKeys, operator_edges, reads, summary_sources
from tests.unit.ch_fake import RecordingCH
from tests.unit.memory_store import seed_summary_sources

# A removal the caller does not hold: a row of the target that carries it is left out.
_LAPSED = "ops#1:public"


def _row(
    key: str, namespace: str = "team", *, label_set_id: int = 0, **more: Any
) -> dict[str, Any]:
    """One answer row of the read: a key's label set."""
    return {
        "memory_key": key,
        "namespace": namespace,
        "label_set_id": label_set_id,
        "reach_removed": [],
        "input_namespaces": [],
        **more,
    }


@pytest.fixture
def scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller reads label set 7 of the shadow and not 9, and does not hold `_LAPSED`."""
    held = label_scope.LabelScope(
        targets=("team",), shadows={"team~derived": (7,)}, unheld={"team": (_LAPSED,)}
    )

    async def scope_of(_org: str, targets: Any) -> label_scope.LabelScope:
        assert list(targets) == ["team"]
        return held

    monkeypatch.setattr(label_scope, "scope", scope_of)


async def test_a_key_is_hidden_when_no_live_row_of_it_is_read(scope: None) -> None:
    ch = RecordingCH().on(
        "FROM loom.memory FINAL",
        [
            _row("labelled", "team~derived", label_set_id=9),
            _row("shared", "team~derived", label_set_id=7),
            _row("lapsed", reach_removed=[_LAPSED]),
            _row("moved"),
            _row("moved", "team~derived", label_set_id=9),
            _row("plain"),
        ],
    )
    asked = ["plain", "labelled", "shared", "lapsed", "moved", "summary:s1", "plain"]
    found = await reads.hidden_keys("acme", "team", asked, ch=ch)  # type: ignore[arg-type]
    # One row the caller reads keeps a key, and a key no live row holds is no row's.
    assert found == HiddenKeys({"labelled", "lapsed"}, set(asked) - {"summary:s1"})
    (read,) = ch.statements()
    assert "tombstoned_at IS NULL" in read.sql
    assert read.params["keys"] == sorted(set(asked))
    # Every live row of the namespace and its shadow, whatever the caller may read, one
    # answer row per label set of a key, whatever its user and session.
    assert ["team", "team~derived"] in read.params.values()
    assert "SELECT DISTINCT memory_key" in read.sql and "LIMIT {lim:UInt32}" in read.sql
    assert "user_id" not in read.sql and "session_id" not in read.sql


async def test_a_writers_key_is_withheld_when_any_of_its_rows_is_not_read(scope: None) -> None:
    ch = RecordingCH().on(
        "FROM loom.memory FINAL",
        [
            # Two users hold `prefs`; the caller does not hold the removal on u1's row.
            _row("prefs", agent="a", uid="u1", reach_removed=[_LAPSED]),
            _row("prefs", agent="a", uid="u2"),
            # One of u3's rows of `plan`, in another session, is of a set the caller does
            # not read.
            _row("plan", agent="a", uid="u3"),
            _row("plan", "team~derived", label_set_id=9, agent="a", uid="u3"),
            # A row stored with '' for no user answers as '-'.
            _row("notes", agent="a", uid="-", reach_removed=[_LAPSED]),
        ],
    )
    asked = [("a", "u1", "prefs"), ("a", "u2", "prefs"), ("a", "u3", "plan")]
    asked += [("a", "", "notes"), ("a", "u4", "gone")]
    withheld = await reads.withheld_writer_keys("acme", "team", asked, ch=ch)  # type: ignore[arg-type]
    assert withheld == {("a", "u1", "prefs"), ("a", "u3", "plan"), ("a", "-", "notes")}
    (read,) = ch.statements()
    # Both spellings of no user are bound, and the rows answer per writer and label set,
    # whatever their session.
    assert ("a", "", "notes") in read.params["writers"]
    assert ("a", "-", "notes") in read.params["writers"]
    assert read.params["writers"] == sorted(read.params["writers"])
    assert "(agent, user_id, memory_key) IN {writers:Array(Tuple(String, String, String))}" in (
        read.sql
    )
    assert "SELECT DISTINCT agent" in read.sql and "session_id" not in read.sql
    assert ["team", "team~derived"] in read.params.values()


async def test_no_key_reads_nothing() -> None:
    ch = RecordingCH()
    assert await reads.hidden_keys("acme", "team", [], ch=ch) == HiddenKeys(set(), set())  # type: ignore[arg-type]
    assert not await reads.withheld_writer_keys("acme", "team", [], ch=ch)  # type: ignore[arg-type]
    assert ch.calls == []


def _edge(a: str, b: str) -> dict[str, Any]:
    return {"from_key": a, "to_key": b, "relation": "supports", "explanation": f"{a} backs {b}"}


@pytest.fixture
def hidden(monkeypatch: pytest.MonkeyPatch) -> list[set[Any]]:
    """`hidden_keys` that hides `secret`, `vault` and `gone`, of the keys live rows hold:
    every key but those of session digests, a row a writer keyed `summary:weekly` aside, and
    `withheld_writer_keys` that withholds u1's `prefs`, with what each call asked."""
    asked: list[set[Any]] = []

    async def hidden_keys(org: str, namespace: str, keys: Any) -> HiddenKeys:
        assert (org, namespace) == ("o", "team")
        asked.append(set(keys))
        held = {k for k in keys if not k.startswith("summary:") or k == "summary:weekly"}
        return HiddenKeys({"secret", "vault", "gone"} & held, held)

    async def withheld_writer_keys(
        org: str, namespace: str, writer_keys: Any
    ) -> set[tuple[str, str, str]]:
        assert (org, namespace) == ("o", "team")
        asked.append(set(writer_keys))
        return {("a", "u1", "prefs")} & set(writer_keys)

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    monkeypatch.setattr(memory_repo, "withheld_writer_keys", withheld_writer_keys)
    return asked


async def test_a_link_naming_a_hidden_row_is_left_out_and_the_page_moves_past_it(
    monkeypatch: pytest.MonkeyPatch, hidden: list[set[Any]]
) -> None:
    stored = [_edge("a", "b"), _edge("a", "secret"), _edge("gone", "b"), _edge("c", "d")]

    async def list_live(_org: str, _ns: str, *, limit: int, **_: Any) -> list[dict[str, Any]]:
        return stored[:limit]

    monkeypatch.setattr(operator_edges, "list_live", list_live)

    async def page(limit: int) -> Any:
        asked = MemoryExportEvidenceInput(org="o", namespace="team", kind="edges", limit=limit)
        return await evidence_transfer._export_edges(asked)

    first = await page(3)
    assert [(e.from_key, e.to_key) for e in first.edges] == [("a", "b")]
    assert hidden == [{"a", "b", "secret", "gone"}]
    # The cursor follows the last link read, so the next page starts after the left-out ones.
    assert first.has_more
    assert evidence_transfer._decode_edge_cursor(first.next_cursor) == ("gone", "b", "supports")
    # A page whose every link names a hidden row is empty and still moves on.
    stored[:] = [_edge("a", "secret"), _edge("c", "d")]
    empty = await page(1)
    assert empty.edges == [] and empty.has_more
    assert evidence_transfer._decode_edge_cursor(empty.next_cursor) == ("a", "secret", "supports")


async def test_a_link_to_a_session_digest_the_export_leaves_out_is_left_out(
    monkeypatch: pytest.MonkeyPatch,
    scope: None,
    hidden: list[set[Any]],
    no_blacklisted_values: None,
) -> None:
    """Fails when a link names a session whose digest the export does not serve: the link
    would tell the caller the session's id and its place in the chain of digests."""
    identity = {"org": "o", "namespace": "team", "agent": "a", "user_id": "u1"}
    digests = [
        {**identity, "session_id": "s1", "summary_text": "short answers", "derived_from": ["p"]},
        {**identity, "session_id": "s2", "summary_text": "the old plan", "derived_from": ["q"]},
    ]
    seed_summary_sources(monkeypatch, digests)
    seeded = summary_sources.memory_rows_by_identity_keys

    async def heads(keys: Any, **kw: Any) -> dict[Any, Any]:
        # The source of `q` carries a removal the caller does not hold.
        found = await seeded(keys, **kw)
        lapsed = {"reach_removed": [_LAPSED]}
        return {k: h.model_copy(update=lapsed) if k[-1] == "q" else h for k, h in found.items()}

    monkeypatch.setattr(summary_sources, "memory_rows_by_identity_keys", heads)
    asked: list[list[str]] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            assert "loom.session_summaries" in sql
            asked.append(params["sessions"])
            return [d for d in digests if d["session_id"] in params["sessions"]]

    stored = [
        _edge("summary:s1", "a"),
        _edge("summary:s1", "summary:s2"),
        _edge("summary:s1", "summary:s3"),
        _edge("summary:s1", "secret"),
    ]

    async def list_live(_org: str, _ns: str, *, limit: int, **_: Any) -> list[dict[str, Any]]:
        return stored[:limit]

    monkeypatch.setattr(evidence_transfer, "get_client", lambda: _CH())
    monkeypatch.setattr(operator_edges, "list_live", list_live)
    page = await evidence_transfer._export_edges(
        MemoryExportEvidenceInput(org="o", namespace="team", kind="edges")
    )
    # s2's digest repeats a row the caller does not read, and s3 has none.
    assert [(e.from_key, e.to_key) for e in page.edges] == [("summary:s1", "a")]
    assert asked == [["s1", "s2", "s3"]]
    # A page that names no session digest reads none.
    stored[:] = [_edge("a", "b")]
    page = await evidence_transfer._export_edges(
        MemoryExportEvidenceInput(org="o", namespace="team", kind="edges")
    )
    assert [(e.from_key, e.to_key) for e in page.edges] == [("a", "b")]
    assert asked == [["s1", "s2", "s3"]]


async def test_a_link_to_a_row_keyed_like_a_session_digest_follows_the_row(
    monkeypatch: pytest.MonkeyPatch, scope: None, hidden: list[set[Any]]
) -> None:
    """Fails when every `summary:` end is taken for a session digest: a writer may key a row
    `summary:weekly`, and a link to it, a row the caller reads, would be left out for want of
    a session `weekly` with a digest. An end no live row holds still follows its digest."""
    asked: list[list[str]] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            assert "loom.session_summaries" in sql
            asked.append(params["sessions"])
            return []

    stored = [_edge("summary:weekly", "plan"), _edge("summary:s9", "plan")]

    async def list_live(_org: str, _ns: str, *, limit: int, **_: Any) -> list[dict[str, Any]]:
        return stored[:limit]

    monkeypatch.setattr(evidence_transfer, "get_client", lambda: _CH())
    monkeypatch.setattr(operator_edges, "list_live", list_live)
    page = await evidence_transfer._export_edges(
        MemoryExportEvidenceInput(org="o", namespace="team", kind="edges")
    )
    assert [(e.from_key, e.to_key) for e in page.edges] == [("summary:weekly", "plan")]
    # Both ends are read as rows and as digests, the two reads side by side.
    assert asked == [["s9", "weekly"]]
    assert hidden == [{"summary:weekly", "summary:s9", "plan"}]


def _chunk(index: int, content: str, parent: str = "", user: str = "-") -> dict[str, Any]:
    return {
        "session_id": "s",
        "chunk_index": index,
        "content": content,
        "agent": "a",
        "user_id": user,
        "parent_memory_key": parent,
        "embedding_dim": 2,
    }


async def test_a_chunk_of_a_hidden_row_is_left_out_and_a_chunk_names_only_rows_read(
    monkeypatch: pytest.MonkeyPatch, hidden: list[set[Any]], no_blacklisted_values: None
) -> None:
    stored = [
        _chunk(0, "plain talk"),
        _chunk(1, "about the archive", "note"),
        _chunk(2, "the restricted plan", "secret"),
        # u1's row of `prefs` is withheld and u2's is read: only u2's chunk is served.
        _chunk(3, "short answers", "prefs", "u1"),
        _chunk(4, "long answers", "prefs", "u2"),
        _chunk(5, "more talk"),
    ]

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            assert "loom.memory_chunks" in sql
            return stored[: params["lim"]]

    async def links(_ch: Any, **_k: Any) -> dict[tuple[str, int], list[str]]:
        found = {("s", 0): ["k", "gone"], ("s", 1): ["vault"], ("s", 4): ["prefs"]}
        return {("s", i): found.get(("s", i), []) for i in range(6)}

    async def marks(_org: str, _ns: str, keys: Any, **_k: Any) -> memory_repo.EvidenceMarks:
        # `vault`, a row the caller does not read, had a high version.
        return memory_repo.EvidenceMarks({"vault"} & set(keys), set(keys))

    monkeypatch.setattr(evidence_transfer, "get_client", lambda: _CH())
    monkeypatch.setattr(chunk_links, "chunk_memory_keys", links)
    monkeypatch.setattr(memory_repo, "evidence_marks", marks)
    page = await evidence_transfer.handle_memory_export_evidence(
        MemoryExportEvidenceInput(org="o", namespace="team", kind="chunks", limit=5)
    )
    # The secret row's chunk and u1's chunk of `prefs` are left out unseen, the chunk
    # linked to the high row is held back as high, and the chunks the caller keeps name only
    # the keys it reads.
    assert [(c.chunk_index, c.memory_keys) for c in page.chunks] == [(0, ["k"]), (4, ["prefs"])]
    assert page.held_high == 1
    assert sorted(hidden, key=len) == [
        {("a", "-", "note"), ("a", "-", "secret"), ("a", "u1", "prefs"), ("a", "u2", "prefs")},
        {"note", "secret", "prefs", "k", "gone", "vault"},
    ]
    # The cursor follows the last chunk read, kept or not.
    assert page.has_more
    assert evidence_transfer._decode_cursor(page.next_cursor) == ("s", 4)


@pytest.mark.parametrize("kind", ["chunks", "digests", "edges"])
async def test_a_request_bound_below_the_namespace_is_refused_before_any_read(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Fails when an export reaches a request bound to one user: none of its reads keeps the
    answer inside that scope, so the handler refuses it, as the transports do first."""

    def no_client() -> Any:
        raise AssertionError("read under a narrowed scope")

    monkeypatch.setattr(evidence_transfer, "get_client", no_client)
    one_user = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    with read_filters_bound(None, one_user), pytest.raises(AuthInsufficientError):
        await evidence_transfer.handle_memory_export_evidence(
            MemoryExportEvidenceInput(org="o", namespace="team", kind=kind)
        )


async def test_a_digest_of_a_row_the_caller_does_not_read_is_left_out(
    monkeypatch: pytest.MonkeyPatch, scope: None, no_blacklisted_values: None
) -> None:
    identity = {"org": "o", "namespace": "team", "agent": "a", "user_id": "u1"}
    digests = [
        {**identity, "session_id": "s1", "summary_text": "short answers", "derived_from": ["p"]},
        {**identity, "session_id": "s2", "summary_text": "the old plan", "derived_from": ["q"]},
    ]
    seed_summary_sources(monkeypatch, digests)
    seeded = summary_sources.memory_rows_by_identity_keys

    async def heads(keys: Any, **kw: Any) -> dict[Any, Any]:
        # The source of `q` carries a removal the caller does not hold.
        found = await seeded(keys, **kw)
        lapsed = {"reach_removed": [_LAPSED]}
        return {k: h.model_copy(update=lapsed) if k[-1] == "q" else h for k, h in found.items()}

    monkeypatch.setattr(summary_sources, "memory_rows_by_identity_keys", heads)

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            assert "loom.session_summaries" in sql
            return digests

    async def marks(_org: str, _ns: str, keys: Any, **_k: Any) -> memory_repo.EvidenceMarks:
        return memory_repo.EvidenceMarks(set(), set(keys))

    monkeypatch.setattr(evidence_transfer, "get_client", lambda: _CH())
    monkeypatch.setattr(memory_repo, "evidence_marks", marks)
    page = await evidence_transfer.handle_memory_export_evidence(
        MemoryExportEvidenceInput(org="o", namespace="team", kind="digests")
    )
    assert [d.session_id for d in page.digests] == ["s1"]
    assert page.held_high == 0
