"""memory.export_evidence serves a typed link, a chunk and a digest only beside the rows they
name: a link with an end at a key the caller reads no row of is left out, and so is a chunk
whose parent key the caller reads no row of, or one of whose writer's rows of that key the
caller does not read, even while another user's row of the key is read; a chunk names only
the linked keys the caller reads a row of, and a digest any of whose source rows the
caller's label scope leaves out is left out, as is a link to the session of a digest the
export does not serve, unless a live row holds that `summary:` key. A key is judged by its
live rows in the namespace and its derived shadow, else by its newest deleted row there: it
is hidden when the request's label scope admits none of those rows, and a writer's key is
withheld when it leaves out any of that writer's rows of it, so a deleted row stays hidden
from a caller who could not read it; a key no row holds (a digest's) is neither. A page
reads on past the items it leaves out until it holds `limit` items or the listing ends, and
its cursor names the last item it serves; one that reads its whole scan budget short of
that refuses. Each page notes what it serves for the run's record: a chunk with the label
columns of its row, a digest or a link as a row of the namespace, a link with the rows read
at its ends. The export reads the whole namespace: a request bound below it is refused
before any read."""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import ch_params, label_scope, request_work
from server.core.errors import AuthInsufficientError, BackendUnavailableError
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, read_filters_bound
from server.memory.api.models_evidence_transfer import MemoryExportEvidenceInput
from server.memory.app import chunk_links, evidence_transfer, filled_pages, link_ends
from server.memory.app.link_ends import Ends
from server.memory.store import HiddenKeys, operator_edges, reads, summary_sources
from server.observability import audit
from tests.unit.ch_fake import RecordingCH
from tests.unit.memory_store import seed_summary_sources

# A removal the caller does not hold: a row of the target that carries it is left out.
_LAPSED = "ops#1:public"


def _row(
    key: str,
    namespace: str = "team",
    *,
    label_set_id: int = 0,
    deleted: int = 0,
    **more: Any,
) -> dict[str, Any]:
    """One answer row of the read: a key's live label set, or with `deleted` the newest
    version of its deleted rows under one."""
    return {
        "memory_key": key,
        "namespace": namespace,
        "label_set_id": label_set_id,
        "reach_removed": [],
        "input_namespaces": [],
        "row_actor": "",
        "newest": deleted or 1,
        "deleted_at": "2026-10-01 10:00:00" if deleted else None,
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


async def test_a_key_is_hidden_when_no_row_it_is_judged_by_is_read(scope: None) -> None:
    """Fails when a key no live row holds hides nothing: a link to a row deleted under a
    label set the caller does not read would be served once the row is deleted."""
    ch = RecordingCH().on(
        "FROM loom.memory FINAL",
        [
            _row("labelled", "team~derived", label_set_id=9),
            _row("shared", "team~derived", label_set_id=7),
            _row("lapsed", reach_removed=[_LAPSED]),
            _row("moved"),
            _row("moved", "team~derived", label_set_id=9),
            _row("plain"),
            # A live row the caller reads outranks a deleted one it does not.
            _row("revived", "team~derived", label_set_id=9, deleted=5),
            _row("revived"),
            # Deleted alone: under a set the caller does not read, under one it reads, and
            # last under one it does not read after one it reads.
            _row("secret", "team~derived", label_set_id=9, deleted=5),
            _row("dropped", deleted=5),
            _row("redone", deleted=5),
            _row("redone", "team~derived", label_set_id=9, deleted=6),
            # Deleted under both names at one version: the shadow's row is judged.
            _row("tied", "team~derived", label_set_id=9, deleted=5),
            _row("tied", deleted=5),
        ],
    )
    asked = ["plain", "labelled", "shared", "lapsed", "moved", "summary:s1", "plain"]
    asked += ["revived", "secret", "dropped", "redone", "tied"]
    found = await reads.hidden_keys("acme", "team", asked, ch=ch)  # type: ignore[arg-type]
    # One row the caller reads keeps a key, a key whose rows are all deleted is judged by
    # the newest of them, and a key no row holds is no row's.
    live = {"plain", "labelled", "shared", "lapsed", "moved", "revived"}
    assert found[:2] == ({"labelled", "lapsed", "secret", "redone", "tied"}, live)
    # Of each key it keeps, the rows the caller reads, which a link's record takes.
    assert {
        k: [(r["namespace"], r["label_set_id"]) for r in rows] for k, rows in found.read.items()
    } == {
        "plain": [("team", 0)],
        "shared": [("team~derived", 7)],
        "moved": [("team", 0)],
        "revived": [("team", 0)],
        "dropped": [("team", 0)],
    }
    (read,) = ch.statements()
    assert "tombstoned_at IS NULL" not in read.sql and "isNull(tombstoned_at)" in read.sql
    # The keys go in one table of the request's body, not a form field at a time.
    assert read.external_data is not None and "keys" not in read.params
    (table,) = read.external_data.files
    sent = [json.loads(line)["memory_key"] for line in table.data.decode().splitlines()]
    assert (table.name, sent) == ("judged_keys", sorted(set(asked)))
    # Every row of the namespace and its shadow, whatever the caller may read, one answer
    # row per label set and state of a key, whatever its user and session.
    assert ["team", "team~derived"] in read.params.values()
    assert "GROUP BY memory_key" in read.sql and "LIMIT {lim:UInt32}" in read.sql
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
            # u5's rows of `old` are all deleted, the newest under a set the caller does not
            # read; u6's under one it reads.
            _row("old", agent="a", uid="u5", deleted=5),
            _row("old", "team~derived", label_set_id=9, agent="a", uid="u5", deleted=6),
            _row("old", agent="a", uid="u6", deleted=5),
        ],
    )
    asked = [("a", "u1", "prefs"), ("a", "u2", "prefs"), ("a", "u3", "plan")]
    asked += [("a", "", "notes"), ("a", "u4", "gone"), ("a", "u5", "old"), ("a", "u6", "old")]
    withheld = await reads.withheld_writer_keys("acme", "team", asked, ch=ch)  # type: ignore[arg-type]
    assert withheld == {
        ("a", "u1", "prefs"),
        ("a", "u3", "plan"),
        ("a", "-", "notes"),
        ("a", "u5", "old"),
    }
    (read,) = ch.statements()
    # Both spellings of no user are bound, and the rows answer per writer and label set,
    # whatever their session.
    assert ("a", "", "notes") in read.params["writers"]
    assert ("a", "-", "notes") in read.params["writers"]
    assert read.params["writers"] == sorted(read.params["writers"])
    assert "(agent, user_id, memory_key) IN {writers:Array(Tuple(String, String, String))}" in (
        read.sql
    )
    assert "GROUP BY agent, uid, memory_key" in read.sql and "session_id" not in read.sql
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
        live = {k for k in keys if not k.startswith("summary:") or k == "summary:weekly"}
        return HiddenKeys({"secret", "vault", "gone"} & live, live)

    async def withheld_writer_keys(
        org: str, namespace: str, writer_keys: Any
    ) -> set[tuple[str, str, str]]:
        assert (org, namespace) == ("o", "team")
        asked.append(set(writer_keys))
        return {("a", "u1", "prefs")} & set(writer_keys)

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    monkeypatch.setattr(memory_repo, "withheld_writer_keys", withheld_writer_keys)
    return asked


def _listing(stored: list[dict[str, Any]]) -> Callable[..., Awaitable[list[dict[str, Any]]]]:
    """`operator_edges.list_live` over `stored`: in edge order, past `after`, `limit` at most."""

    async def list_live(
        _org: str, _ns: str, *, limit: int, after: Any = None, **_: Any
    ) -> list[dict[str, Any]]:
        rows = sorted(stored, key=evidence_transfer._edge_at)
        return [r for r in rows if after is None or evidence_transfer._edge_at(r) > after][:limit]

    return list_live


async def _edge_pages(limit: int) -> list[tuple[list[tuple[str, str]], Any]]:
    """Every page of typed links at `limit` a page: its links, and its cursor decoded."""
    pages: list[tuple[list[tuple[str, str]], Any]] = []
    cursor = ""
    while True:
        asked = MemoryExportEvidenceInput(
            org="o", namespace="team", kind="edges", limit=limit, cursor=cursor
        )
        page = await evidence_transfer._export_edges(asked)
        cursor = page.next_cursor
        decoded = evidence_transfer._decode_edge_cursor(cursor)
        pages.append(([(e.from_key, e.to_key) for e in page.edges], decoded))
        assert page.has_more == bool(cursor)
        if not page.has_more:
            return pages


async def test_a_link_naming_a_hidden_row_is_left_out_and_the_page_reads_on_past_it(
    monkeypatch: pytest.MonkeyPatch, hidden: list[set[Any]]
) -> None:
    """Fails when a page ends on a link it leaves out: its cursor, which any client can
    decode, would name that link's keys, and a page short of `limit` that says more follow
    would count it."""
    stored = [_edge("a", "b"), _edge("a", "secret"), _edge("gone", "b"), _edge("c", "d")]
    monkeypatch.setattr(operator_edges, "list_live", _listing(stored))
    # Each page holds one link and its cursor names that link, read past those left out.
    assert await _edge_pages(1) == [([("a", "b")], ("a", "b", "supports")), ([("c", "d")], None)]
    # Each page read on, twice as many links each time, until it served one past its limit
    # or the listing ended.
    assert hidden == [
        {"a", "b", "secret"},
        {"c", "d", "gone", "b"},
        {"a", "secret", "c", "d"},
        {"gone", "b"},
    ]
    # A listing that ends on links left out ends with the last link served, and one whose
    # every link is left out is one empty page: no page says more follow.
    stored[:] = [_edge("a", "b"), _edge("a", "secret")]
    assert await _edge_pages(1) == [([("a", "b")], None)]
    stored[:] = [_edge("a", "secret"), _edge("gone", "b")]
    assert await _edge_pages(1) == [([], None)]


async def test_a_page_short_of_its_limit_after_its_scan_budget_is_refused(
    monkeypatch: pytest.MonkeyPatch, hidden: list[set[Any]]
) -> None:
    """Fails when a page that reads its whole scan budget answers short with more to come,
    which would count the links it left out."""
    stored = [_edge(f"k{i}", "secret") for i in range(6)] + [_edge("z", "b")]
    monkeypatch.setattr(operator_edges, "list_live", _listing(stored))
    monkeypatch.setattr(filled_pages, "_PAGE_SCAN_MAX", 6)
    with pytest.raises(BackendUnavailableError):
        await _edge_pages(1)
    # Two links, then four, and the budget is spent.
    assert hidden == [{"k0", "k1", "secret"}, {"k2", "k3", "k4", "k5", "secret"}]
    monkeypatch.setattr(filled_pages, "_PAGE_SCAN_MAX", 7)
    assert await _edge_pages(1) == [([("z", "b")], None)]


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
    monkeypatch.setattr(link_ends, "get_client", lambda: _CH())
    monkeypatch.setattr(operator_edges, "list_live", _listing(stored))
    page = await evidence_transfer._export_edges(
        MemoryExportEvidenceInput(org="o", namespace="team", kind="edges")
    )
    # s2's digest repeats a row the caller does not read, and s3 has none.
    assert [(e.from_key, e.to_key) for e in page.edges] == [("summary:s1", "a")]
    assert asked == [["s1", "s2", "s3"]]
    # Paged one link at a time, each cursor names a link served: none names a link left out,
    # or the session of a digest the caller is not served.
    stored.append(_edge("summary:s1", "zeta"))
    assert await _edge_pages(1) == [
        ([("summary:s1", "a")], ("summary:s1", "a", "supports")),
        ([("summary:s1", "zeta")], None),
    ]
    # A page that names no session digest reads none.
    asked.clear()
    stored[:] = [_edge("a", "b")]
    page = await evidence_transfer._export_edges(
        MemoryExportEvidenceInput(org="o", namespace="team", kind="edges")
    )
    assert [(e.from_key, e.to_key) for e in page.edges] == [("a", "b")]
    assert asked == []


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
    monkeypatch.setattr(link_ends, "get_client", lambda: _CH())
    monkeypatch.setattr(operator_edges, "list_live", _listing(stored))
    page = await evidence_transfer._export_edges(
        MemoryExportEvidenceInput(org="o", namespace="team", kind="edges")
    )
    assert [(e.from_key, e.to_key) for e in page.edges] == [("summary:weekly", "plan")]
    # Both ends are read as rows and as digests, the two reads side by side.
    assert asked == [["s9", "weekly"]]
    assert hidden == [{"summary:weekly", "summary:s9", "plan"}]


async def test_the_sessions_a_page_of_links_names_are_bound_a_form_field_at_a_time(
    monkeypatch: pytest.MonkeyPatch, scope: None
) -> None:
    """Fails when the sessions of a page's digest keys are bound in one parameter: the digest
    chain links each session to the next, so a page names thousands, past the bytes
    ClickHouse takes in one form field, and it would refuse the read."""
    sessions = [str(uuid.UUID(int=i)) for i in range(4_000)]
    asked: list[tuple[str, dict[str, Any]]] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            asked.append((sql, params))
            return []

    monkeypatch.setattr(link_ends, "get_client", lambda: _CH())
    keys = [f"summary:{s}" for s in sessions]
    # No session has a digest: every link to one is left out.
    assert await link_ends.withheld_digests("o", "team", keys, scope=WHOLE_NAMESPACE) == set(keys)
    [(sql, params)] = asked
    bound = {name: part for name, part in params.items() if name.startswith("sessions")}
    assert len(bound) > 1 and all(ch_params.fits(part) for part in bound.values())
    assert [s for part in bound.values() for s in part] == sorted(sessions)
    assert all(f"{{{name}:Array(String)}}" in sql for name in bound)


async def test_a_link_page_notes_each_link_and_the_rows_read_at_its_ends(
    monkeypatch: pytest.MonkeyPatch, scope: None
) -> None:
    """Fails when a link page serves a link its handler does not note, so the run's record
    falls back to every label set the request may read, or notes the rows at the ends of a
    link it leaves out: the record takes a link as a row of the namespace, with the rows
    read at its ends, whose writer may have drawn its explanation from them."""
    read = {
        "mine": [_row("mine", "team~derived", label_set_id=7)],
        "theirs": [_row("theirs", "team~derived", label_set_id=8)],
    }

    async def judged(_org: str, _ns: str, keys: Any, *, scope: ReadFilters) -> Ends:
        assert scope == WHOLE_NAMESPACE
        return Ends({"secret"} & set(keys), {k: v for k, v in read.items() if k in keys})

    stored = [_edge("mine", "anchor"), _edge("theirs", "secret")]
    monkeypatch.setattr(evidence_transfer, "judged_ends", judged)
    monkeypatch.setattr(operator_edges, "list_live", _listing(stored))
    with request_work.collect_served() as served:
        page = await evidence_transfer._export_edges(
            MemoryExportEvidenceInput(org="o", namespace="team", kind="edges")
        )
    assert [(e.from_key, e.to_key) for e in page.edges] == [("mine", "anchor")]
    assert (served.namespaces, served.label_sets) == ({"team"}, {("team~derived", 7)})
    assert not served.fallback_shadows
    # A page that serves no link notes nothing.
    stored[:] = [_edge("theirs", "secret")]
    with request_work.collect_served() as served:
        await evidence_transfer._export_edges(
            MemoryExportEvidenceInput(org="o", namespace="team", kind="edges")
        )
    assert not served.namespaces and not served.label_sets


def _chunk(index: int, content: str, parent: str = "", user: str = "-") -> dict[str, Any]:
    return {
        "namespace": "team",
        "session_id": "s",
        "import_user_id": "",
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
    """Fails when a served chunk names a key the caller reads no row of, or when a chunk
    held back as high by such a key alone is served on request or counted in `held_high`,
    which tells that a row the caller cannot read was once high."""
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
            # The chunks the caller admits at the page's positions (`_links_of`).
            if "AS sha" in sql:
                return []
            # Every chunk is of session `s`: the cursor's index alone places a page.
            after = params.get("c_idx", -1)
            return [c for c in stored if c["chunk_index"] > after][: params["lim"]]

    async def links(_ch: Any, **_k: Any) -> dict[tuple[str, str, int, str, str], list[str]]:
        found = {
            ("team", "s", 0, "", ""): ["k", "gone"],
            ("team", "s", 1, "", ""): ["vault"],
            ("team", "s", 4, "", ""): ["prefs"],
        }
        return {("team", "s", i, "", ""): found.get(("team", "s", i, "", ""), []) for i in range(6)}

    async def marks(_org: str, _ns: str, keys: Any, **_k: Any) -> memory_repo.EvidenceMarks:
        # `vault`, a row the caller does not read, had a high version.
        return memory_repo.EvidenceMarks({"vault"} & set(keys), set(keys))

    audits: list[list[dict[str, Any]]] = []

    async def emit_many(_event: str, **kw: Any) -> None:
        audits.append(kw["subjects"])

    monkeypatch.setattr(evidence_transfer, "get_client", lambda: _CH())
    monkeypatch.setattr(chunk_links, "chunk_memory_keys", links)
    monkeypatch.setattr(memory_repo, "evidence_marks", marks)
    monkeypatch.setattr(audit, "emit_many", emit_many)
    page = await evidence_transfer.handle_memory_export_evidence(
        MemoryExportEvidenceInput(org="o", namespace="team", kind="chunks", limit=5)
    )
    # The secret row's chunk, u1's chunk of `prefs` and the chunk held back only by its link
    # to the high row the caller does not read are left out unseen and uncounted, and the
    # chunks the caller keeps name only the keys it reads.
    assert [(c.chunk_index, c.memory_keys) for c in page.chunks] == [
        (0, ["k"]),
        (4, ["prefs"]),
        (5, []),
    ]
    assert page.held_high == 0
    assert sorted(hidden, key=len) == [
        {("a", "-", "note"), ("a", "-", "secret"), ("a", "u1", "prefs"), ("a", "u2", "prefs")},
        {"note", "secret", "prefs", "k", "gone", "vault"},
    ]
    # The page read on to the listing's end short of five chunks: it says no more follow.
    assert not page.has_more and page.next_cursor == ""
    # Two a page: the first reads on past the chunks left out, and its cursor names the
    # last chunk it serves.
    first = await evidence_transfer.handle_memory_export_evidence(
        MemoryExportEvidenceInput(org="o", namespace="team", kind="chunks", limit=2)
    )
    assert [c.chunk_index for c in first.chunks] == [0, 4] and first.held_high == 0
    following = MemoryExportEvidenceInput(
        org="o", namespace="team", kind="chunks", limit=2, cursor=first.next_cursor
    )
    assert first.has_more and evidence_transfer._chunk_after(following) == ("s", 4, "", "", 0)
    rest = await evidence_transfer.handle_memory_export_evidence(following)
    assert [c.chunk_index for c in rest.chunks] == [5] and not rest.has_more
    assert rest.held_high == 0
    # Asked for high chunks, the export still leaves out the chunk held back by the high
    # hidden row alone, and releases nothing to audit.
    every = await evidence_transfer.handle_memory_export_evidence(
        MemoryExportEvidenceInput(
            org="o", namespace="team", kind="chunks", limit=5, include_high=True
        )
    )
    assert [(c.chunk_index, c.memory_keys) for c in every.chunks] == [
        (0, ["k"]),
        (4, ["prefs"]),
        (5, []),
    ]
    assert audits == []


async def test_a_chunk_held_back_by_a_key_the_caller_reads_is_counted_and_released(
    monkeypatch: pytest.MonkeyPatch, hidden: list[set[Any]], no_blacklisted_values: None
) -> None:
    """Fails when a chunk held back as high by a key the caller reads is left out of
    `held_high`, or is not released on request, or when the audit row of its release
    names a key the caller reads no row of beside it."""
    stored = [_chunk(0, "plain talk"), _chunk(1, "about the archive", "note"), _chunk(2, "end")]

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            if "AS sha" in sql:
                return []
            after = params.get("c_idx", -1)
            return [c for c in stored if c["chunk_index"] > after][: params["lim"]]

    async def links(_ch: Any, **_k: Any) -> dict[tuple[str, str, int, str, str], list[str]]:
        # Chunk 1 is linked to `hot`, a key the caller reads that had a high version, and to
        # `vault`, a hidden key that had one too.
        return {("team", "s", i, "", ""): (["hot", "vault"] if i == 1 else []) for i in range(3)}

    async def marks(_org: str, _ns: str, keys: Any, **_k: Any) -> memory_repo.EvidenceMarks:
        return memory_repo.EvidenceMarks({"hot", "vault"} & set(keys), set(keys))

    audits: list[list[dict[str, Any]]] = []

    async def emit_many(_event: str, **kw: Any) -> None:
        audits.append(kw["subjects"])

    monkeypatch.setattr(evidence_transfer, "get_client", lambda: _CH())
    monkeypatch.setattr(chunk_links, "chunk_memory_keys", links)
    monkeypatch.setattr(memory_repo, "evidence_marks", marks)
    monkeypatch.setattr(audit, "emit_many", emit_many)
    page = await evidence_transfer.handle_memory_export_evidence(
        MemoryExportEvidenceInput(org="o", namespace="team", kind="chunks", limit=5)
    )
    assert ([c.chunk_index for c in page.chunks], page.held_high) == ([0, 2], 1)
    every = await evidence_transfer.handle_memory_export_evidence(
        MemoryExportEvidenceInput(
            org="o", namespace="team", kind="chunks", limit=5, include_high=True
        )
    )
    assert [(c.chunk_index, c.memory_keys) for c in every.chunks] == [
        (0, []),
        (1, ["hot"]),
        (2, []),
    ]
    assert audits == [
        [
            {
                "kind": "chunks",
                "session_id": "s",
                "chunk_index": 1,
                "memory_keys": ["note", "hot"],
            }
        ]
    ]


async def test_a_chunk_page_notes_each_chunk_it_serves_with_its_label_columns(
    monkeypatch: pytest.MonkeyPatch, hidden: list[set[Any]], no_blacklisted_values: None
) -> None:
    """Fails when a chunk page serves a chunk its handler does not note with the label
    columns of its row, so the run's record falls back to every label set the request may
    read, or notes a chunk it leaves out or holds back as high."""

    def labelled(chunk: dict[str, Any], namespace: str, label_set_id: int) -> dict[str, Any]:
        return {**chunk, "namespace": namespace, "label_set_id": label_set_id, "reach_removed": []}

    stored = [
        labelled(_chunk(0, "plain talk"), "team", 0),
        labelled(_chunk(1, "the kept note", "note"), "team~derived", 7),
        labelled(_chunk(2, "the restricted plan", "secret"), "team~derived", 9),
        # Stored without a vector: held back as high unless asked.
        {**labelled(_chunk(3, "the held plan", "held"), "team~derived", 8), "embedding_dim": 0},
    ]

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            # The chunks the caller admits at the page's positions (`_links_of`).
            if "AS sha" in sql:
                return []
            assert "namespace, label_set_id, reach_removed" in sql
            return stored[: params["lim"]]

    async def links(_ch: Any, **_k: Any) -> dict[tuple[str, str, int, str, str], list[str]]:
        return {}

    async def marks(_org: str, _ns: str, keys: Any, **_k: Any) -> memory_repo.EvidenceMarks:
        return memory_repo.EvidenceMarks(set(), set(keys))

    monkeypatch.setattr(evidence_transfer, "get_client", lambda: _CH())
    monkeypatch.setattr(chunk_links, "chunk_memory_keys", links)
    monkeypatch.setattr(memory_repo, "evidence_marks", marks)
    with request_work.collect_served() as served:
        page = await evidence_transfer.handle_memory_export_evidence(
            MemoryExportEvidenceInput(org="o", namespace="team", kind="chunks", limit=5)
        )
    assert [c.chunk_index for c in page.chunks] == [0, 1] and page.held_high == 1
    assert (served.namespaces, served.label_sets) == ({"team"}, {("team~derived", 7)})
    assert not served.fallback_shadows and not served.fallback_targets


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
    with request_work.collect_served() as served:
        page = await evidence_transfer.handle_memory_export_evidence(
            MemoryExportEvidenceInput(org="o", namespace="team", kind="digests")
        )
    assert [d.session_id for d in page.digests] == ["s1"]
    assert page.held_high == 0
    # A digest stands on rows of the namespace alone: the run's record takes it as one.
    assert served.namespaces == {"team"} and not served.fallback_shadows
