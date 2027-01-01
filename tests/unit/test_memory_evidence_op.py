"""`memory.evidence`: a memory's source turns, spans and link
scope, readable on the wire so integrity can be measured without ClickHouse.

CH-free: the repository lookup and the client are faked."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch_params, label_scope, pg, request_work
from server.core.errors import BackendTimeoutError, BackendUnavailableError
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.knowledge.app import conversations as conversations_app
from server.knowledge.domain.session_reach import Reach
from server.memory import store as memory_repo
from server.memory.api.models_lifecycle import MemoryEvidenceInput, MemoryEvidenceOutput
from server.memory.app import evidence_reads, evidence_turns
from server.memory.app import ops as _memory_ops
from server.memory.app.evidence_reads import evidence_scope, handle_memory_evidence
from server.memory.domain.head_row import TYPED_HEAD_FIELDS
from server.memory.store import pg_memory
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.operations.registry import ALL_OPERATIONS
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.memory_rows import CONTENT_KEY, sealed
from tests.unit.session_reach_fakes import everyone, mine_only, read_for_a_group
from tests.unit.test_decision_trust import (  # noqa: F401 — the fixtures
    _WORDS,
    _minuted,
    _words,
    records,
)
from tests.unit.test_decision_trust import reads as trust_reads  # noqa: F401 — the fixture


def test_scope_reads_the_support_type_and_the_legacy_window() -> None:
    assert evidence_scope("extracted_from", 26, 29, 1) == "cited"
    assert evidence_scope("lexical_support", 0, 0, 2) == "lexical"
    assert evidence_scope("window", 0, 0, 20) == "window"
    # legacy whole-window links written under extracted_from: many rows,
    # zero-length spans → not a citation
    assert evidence_scope("extracted_from", 0, 0, 21) == "window"
    # a single zero-span extracted_from row is still a citation (span optional)
    assert evidence_scope("extracted_from", 0, 0, 1) == "cited"
    assert evidence_scope("source", 0, 0, 1) == "other"
    # consolidation lineage: the evidence id is a source memory id
    assert evidence_scope("derived_from", 0, 0, 5) == "derived"


def test_op_is_registered_for_viewers() -> None:
    op = next(o for o in ALL_OPERATIONS if o.name == "memory.evidence")
    assert op.required_role.name == "VIEWER"
    assert op.input_model is MemoryEvidenceInput and op.output_model is MemoryEvidenceOutput


class _FakeCH:
    def __init__(
        self,
        links: list[dict[str, Any]],
        evidence: list[dict[str, Any]],
        memories: list[dict[str, Any]] | None = None,
        conversations: list[dict[str, Any]] | None = None,
        heads: list[dict[str, Any]] | None = None,
    ) -> None:
        self.links, self.evidence, self.memories = links, evidence, memories or []
        # The key's live row a read under a `*` user or session finds (`_key_head`).
        self.heads = heads or []
        # loom.conversations of namespace `ns`: one {thread_id, msg_id, writer?} per live
        # message, written by `w-me` unless it names another writer.
        self.conversations = conversations or []
        self.calls: list[dict[str, Any]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append(dict(params or {}))
        if "FROM loom.conversations" in sql:
            assert params is not None and "tombstoned_at IS NULL" in sql
            assert "writer IN {reach_writers:Array(String)}" in sql
            # The reach predicate (`reach_sql`) over namespace `ns`.
            in_reach = [
                c
                for c in self.conversations
                if c["thread_id"] in params["tids"]
                and (
                    "ns" in params["reach_everyone"]
                    or (
                        "ns" in params["reach_mine_ns"]
                        and c.get("writer", "w-me") in params["reach_writers"]
                    )
                )
            ]
            return [
                {
                    "thread_id": t,
                    "live_msgs": [
                        c["msg_id"]
                        for c in in_reach
                        if c["thread_id"] == t and c["msg_id"] in params["mids"]
                    ],
                }
                for t in sorted({c["thread_id"] for c in in_reach})
            ]
        if "memory_belief_sources" in sql:
            assert "NOT tombstoned" in sql and params
            return self.links
        if "FROM loom.memory FINAL" in sql and "memory_id IN" in sql:
            assert params is not None
            return [m for m in self.memories if m["memory_id"] in params["ids"]]
        if "FROM loom.memory FINAL" in sql and "memory_key = {k:String}" in sql:
            return self.heads
        assert "memory_evidence" in sql and params is not None
        return [e for e in self.evidence if e["eid"] in params["ids"]]


class _Row:
    memory_id = "mem-1"
    value = "User's dog Max is awesome at catching frisbees mid-air."
    sensitivity = ""
    source_class = "extracted"
    # The row's identity, where its links are judged: the fake client reads no key.
    namespace, agent, user_id, session_id, memory_key = "ns", "a", "-", "-", "k"


@pytest.mark.asyncio
async def test_handler_pages_links_and_clips_the_span(monkeypatch: pytest.MonkeyPatch) -> None:
    content = "Melanie: Good luck! Also, Max my dog is awesome at catching frisbees mid-air."
    ch = _FakeCH(
        links=[
            {
                "eid": "e1",
                "support_type": "extracted_from",
                "char_start": 26,
                "char_end": 29,
            },
            {
                "eid": "e2",
                "support_type": "lexical_support",
                "char_start": 0,
                "char_end": 0,
            },
        ],
        evidence=[
            {
                "eid": "e1",
                "role": "user",
                "observed_at": datetime(2023, 7, 13, 9, 9),
                "content": content,
            },
            {
                "eid": "e2",
                "role": "user",
                "observed_at": datetime(2023, 7, 13, 9, 5),
                "content": "Melanie: Hey!",
            },
        ],
    )

    async def fake_get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        assert identity.namespace == "ns" and key == "user_dog_max"
        return _Row()

    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await handle_memory_evidence(
        MemoryEvidenceInput(org="o", namespace="ns", agent="a", memory_key="user_dog_max", limit=1)
    )
    assert out.found and out.memory_id == "mem-1" and out.value.startswith("User's dog Max")
    # counts cover all links; the page is one item
    assert (out.cited, out.lexical, out.window) == (1, 1, 0) and out.truncated
    assert len(out.items) == 1
    it = out.items[0]
    assert it.evidence_id == "e1" and it.scope == "cited" and it.span == "Max"
    assert it.role == "user" and it.content == content
    # only the paged ids were fetched from the evidence table
    assert ch.calls[1]["ids"] == ["e1"]


@pytest.mark.asyncio
async def test_missing_key_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        return None

    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)
    monkeypatch.setattr(_memory_ops, "__name__", _memory_ops.__name__)  # no-op guard
    out = await handle_memory_evidence(
        MemoryEvidenceInput(org="o", namespace="ns", agent="a", memory_key="nope")
    )
    assert out.found is False and out.items == []


class _DerivedRow(_Row):
    memory_id = "mem-d"
    value = "User keeps two dogs, Max and Bowie."
    sensitivity = ""
    source_class = "derived"


def _ch_source(mid: str, key: str, value: str, at: datetime, cls: str) -> dict[str, Any]:
    """ClickHouse's row of source memory `mid` at `key` in the target."""
    return {
        "memory_id": mid,
        "namespace": "ns",
        "memory_key": key,
        "value": value,
        "created_at": at,
        "source_class": cls,
        "input_namespaces": [],
        "label_set_id": 0,
        "reach_removed": [],
    }


@pytest.mark.asyncio
async def test_derived_links_resolve_to_the_source_memories(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _FakeCH(
        links=[
            {"eid": "m1", "support_type": "derived_from", "char_start": 0, "char_end": 0},
            {"eid": "m2", "support_type": "derived_from", "char_start": 0, "char_end": 0},
        ],
        evidence=[],
        memories=[
            _ch_source(
                "m1", "user_dog_max", "User has a dog named Max.", datetime(2026, 9, 1), "imported"
            ),
            _ch_source(
                "m2",
                "user_dog_bowie",
                "User has a dog named Bowie.",
                datetime(2026, 9, 2),
                "asserted",
            ),
        ],
    )

    async def fake_get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        return _DerivedRow()

    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await handle_memory_evidence(
        MemoryEvidenceInput(org="o", namespace="ns", agent="a", memory_key="consolidated:dogs")
    )
    assert out.found and out.derived == 2 and out.cited == 0
    assert [it.scope for it in out.items] == ["derived", "derived"]
    # A memory is no turn: no conversation to open or to say is missing.
    assert [(it.thread_id, it.recorded) for it in out.items] == [("", None), ("", None)]
    assert out.items[0].role == "memory" and out.items[0].content.startswith("[user_dog_max] ")
    # Each item names its source memory's copied class, and the answer the memory's, so the
    # fence reads a copied source's text as copied whatever the derived row's class; Loom's
    # own text names "".
    assert [it.source_class for it in out.items] == ["imported", ""]
    assert out.source_class == ""
    # the second read went to loom.memory for the source ids, not to the evidence table
    assert ch.calls[1]["ids"] == ["m1", "m2"]


@pytest.mark.asyncio
async def test_a_row_that_names_no_class_is_named_imported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A memory, or a derived item's source memory, written before rows stored a class
    names `imported`, so the fence reads its text as copied. Fails when either names ""."""
    ch = _FakeCH(
        links=[{"eid": "m1", "support_type": "derived_from", "char_start": 0, "char_end": 0}],
        evidence=[],
        memories=[
            _ch_source("m1", "user_dog_max", "User has a dog named Max.", datetime(2026, 9, 1), "")
        ],
    )

    class _Unclassed(_DerivedRow):
        source_class = ""

    async def fake_get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        return _Unclassed()

    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await handle_memory_evidence(
        MemoryEvidenceInput(org="o", namespace="ns", agent="a", memory_key="consolidated:dogs")
    )
    assert (out.source_class, [it.source_class for it in out.items]) == ("imported", ["imported"])


@pytest.mark.asyncio
@pytest.mark.parametrize("found_by", ["key", "open user"])
async def test_a_row_in_the_derived_shadow_reads_its_links_where_it_is_stored(
    monkeypatch: pytest.MonkeyPatch, found_by: str
) -> None:
    """Fails when the links of a row stored in its target's derived shadow, or the turns
    they name, are read under the target alone: an extraction links a fact it stores apart
    under the namespace the fact is in, and stores the turns of a call per-item reads
    attribute there too, so its evidence would read as none. The target is read too, where
    a consolidation links a summary's sources and an earlier capture stored its turns; by
    `memory_id` and the links' ids alone either way."""

    class _Apart(_Row):
        namespace, user_id = "ns~derived", "u"

    head = {
        "memory_id": "mem-1",
        "content_sha256": "h",
        "namespace": "ns~derived",
        "value": _Row.value,
        "source_class": "",
        "agent": "a",
        "user_id": "u",
        "session_id": "-",
    }
    link = {"eid": "e1", "support_type": "extracted_from", "char_start": 0, "char_end": 3}
    turn = {"eid": "e1", "role": "user", "observed_at": datetime(2026, 1, 5), "content": "Max!"}
    ch = _FakeCH(links=[link], evidence=[turn], heads=[head])

    async def fake_get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        return _Apart() if found_by == "key" else None

    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    # A key read under any agent, or an open user: the served row names the axis left open.
    agent, user = ("*", "u") if found_by == "key" else ("a", "*")
    out = await handle_memory_evidence(
        MemoryEvidenceInput(org="o", namespace="ns", agent=agent, user_id=user, memory_key="k")
    )
    assert out.found and out.memory_id == "mem-1"
    (links,) = [c for c in ch.calls if "mid" in c]
    assert (links["linked"], links["mid"]) == (["ns", "ns~derived"], "mem-1")
    # The row served, as it is stored, judges its links (`named_memories.rows_term`).
    assert (links["rows"], links["ns"]) == ([("a", "u", "-", "k")], "ns~derived")
    (turns,) = [c for c in ch.calls if "ids" in c]
    assert (turns["ns"], turns["ids"]) == (["ns", "ns~derived"], ["e1"])
    assert [(it.evidence_id, it.content) for it in out.items] == [("e1", "Max!")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("user_id", "session_id"), [("*", "-"), ("u", "*")])
@pytest.mark.parametrize(
    ("stored", "named"), [("imported", "imported"), ("asserted", ""), ("", "imported")]
)
async def test_a_read_under_a_wildcard_user_or_session_names_the_class_of_the_row_it_finds(
    monkeypatch: pytest.MonkeyPatch, user_id: str, session_id: str, stored: str, named: str
) -> None:
    """Under a concrete agent and a `*` user or session the exact read misses and the
    key's live row is read with the open axis (`_key_head`): the answer names that row's
    copied class, `imported` for a row that names none. Fails when that path names no
    class: a copied memory's value is then served unfenced."""
    head = {
        "memory_id": "mem-w",
        "content_sha256": "h",
        "value": "Rotate the keys yearly.",
        "sensitivity": "",
        "memory_type": "semantic",
        "agent": "a",
        "user_id": "u",
        "session_id": "s1",
        "source_resource_id": "",
        "source_class": stored,
    }
    ch = _FakeCH(links=[], evidence=[], heads=[head])

    async def missed(identity: Any, key: str, **kw: Any) -> Any:
        return None

    monkeypatch.setattr(memory_repo, "get_by_key", missed)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await handle_memory_evidence(
        MemoryEvidenceInput(
            org="o",
            namespace="ns",
            agent="a",
            user_id=user_id,
            session_id=session_id,
            memory_key="ops/rotation",
        )
    )
    assert (out.found, out.memory_id, out.value) == (True, "mem-w", "Rotate the keys yearly.")
    assert out.source_class == named


@pytest.mark.asyncio
async def test_a_decision_found_under_a_wildcard_axis_takes_its_trust_from_where_it_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision the open-axis read (`_key_head`) finds in its target's derived shadow takes
    its trust fields from its key there, the name it is stored under, as a read that serves
    the row by its key (`get_by_key`) does. Fails when the trust read keys it by the target,
    whose key holds another row or none: `[('ns', ...)] == [('ns~derived', ...)]`."""
    head = {
        "memory_id": "mem-w",
        "content_sha256": "h",
        "namespace": "ns~derived",
        "value": "Ship on Fridays.",
        "sensitivity": "",
        "memory_type": "decision",
        "agent": "a",
        "user_id": "u",
        "session_id": "s1",
        "source_resource_id": "",
        "source_class": "",
        "label_set_id": 7,
        "reach_removed": [],
    }
    ch = _FakeCH(links=[], evidence=[], heads=[head])
    trusted: list[tuple[str, ...]] = []

    async def missed(identity: Any, key: str, **kw: Any) -> Any:
        return None

    async def apply_page_trust(org: str, pairs: Any, **_: Any) -> None:
        trusted.extend(
            tuple(r[c] for c in ("namespace", "agent", "user_id", "session_id", "memory_key"))
            for _m, r in pairs
        )

    monkeypatch.setattr(memory_repo, "get_by_key", missed)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(evidence_reads, "apply_page_trust", apply_page_trust)
    out = await handle_memory_evidence(
        MemoryEvidenceInput(
            org="o", namespace="ns", agent="a", user_id="u", session_id="*", memory_key="k"
        )
    )
    assert (out.found, out.memory_id) == (True, "mem-w")
    assert trusted == [("ns~derived", "a", "u", "s1", "k")]


class _Authority:
    """The Postgres authority's heads of a key, each served only to a caller whose label
    scope reads its label set (`readable`), as the statement's label condition serves it.
    `requested` records whether each read let in a requested version."""

    def __init__(self, heads: list[dict[str, Any]], readable: set[int]) -> None:
        self.heads, self.readable = heads, readable
        self.calls: list[tuple[tuple[str, ...], list[str], ReadFilters]] = []
        self.requested: list[bool] = []

    async def heads_for_identity(
        self, identity: tuple[str, ...], keys: list[str], *, scope: ReadFilters, **kw: Any
    ) -> dict[str, dict[str, Any]]:
        self.calls.append((identity, list(keys), scope))
        self.requested.append(kw.get("requested", True))
        return {
            h["memory_key"]: h
            for h in self.heads
            if h["memory_key"] in keys and h["label_set_id"] in self.readable
        }


# `k` as ClickHouse still holds it, version 1 in the shadow under label set 3, and as the
# authority holds it, version 2 under label set 9, a revision under a label that admits
# fewer readers; and a link from the row's id to a turn stored apart in the shadow.
_STALE_HEAD = {
    "memory_id": "mem-k",
    "content_sha256": "h",
    "namespace": "ns~derived",
    "value": "The deploy key rotates yearly.",
    "sensitivity": "",
    "memory_type": "semantic",
    "agent": "a",
    "user_id": "u",
    "session_id": "s1",
    "source_resource_id": "",
    "source_class": "extracted",
    "input_namespaces": [],
    "label_set_id": 3,
    "reach_removed": [],
}
_AUTHORITY_HEAD = {
    "org": "o",
    "namespace": "ns~derived",
    "agent": "a",
    "user_id": "u",
    "session_id": "s2",
    "memory_key": "k",
    "memory_id": "mem-k",
    "version": 2,
    "value": "The deploy key rotates monthly.",
    "sensitivity": "",
    "memory_type": "semantic",
    "source_resource_id": "",
    "source_class": "extracted",
    "input_namespaces": ["finance"],
    "label_set_id": 9,
    "reach_removed": [],
}
_APART_LINK = {"eid": "e9", "support_type": "extracted_from", "char_start": 0, "char_end": 6}
_APART_TURN = {
    "eid": "e9",
    "role": "user",
    "observed_at": datetime(2026, 3, 2),
    "content": "Ops rotates the deploy key.",
}


def _open_axis_under_the_authority(
    monkeypatch: pytest.MonkeyPatch, authority: _Authority
) -> _FakeCH:
    """A read under the Postgres authority whose exact read misses, as one under a `*`
    user or session does, with ClickHouse holding `_STALE_HEAD`, the link and the turn.
    The decision trust read adds nothing."""
    ch = _FakeCH(links=[_APART_LINK], evidence=[_APART_TURN], heads=[_STALE_HEAD])

    async def missed(identity: Any, key: str, **kw: Any) -> Any:
        return None

    async def reach(org: str, namespaces: list[str]) -> Reach:
        return everyone(*namespaces)

    async def untrusted(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(evidence_reads, "apply_page_trust", untrusted)
    monkeypatch.setattr(pg_memory, "heads_for_identity", authority.heads_for_identity)
    monkeypatch.setattr(memory_repo, "get_by_key", missed)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(evidence_turns, "session_reach", reach)
    return ch


def _key_heads_read(ch: _FakeCH) -> list[dict[str, Any]]:
    """The ClickHouse statements that read the key's head (`_key_head`)."""
    return [c for c in ch.calls if c.get("k") == "k" and "mid" not in c]


@pytest.mark.asyncio
@pytest.mark.parametrize(("user_id", "session_id"), [("*", "-"), ("u", "*")])
async def test_an_open_axis_read_under_the_postgres_authority_serves_no_link_of_a_revision_it_cannot_read(
    monkeypatch: pytest.MonkeyPatch, user_id: str, session_id: str
) -> None:
    """The authority's head of `k` is a revision under a label set the caller does not
    read, and ClickHouse still holds the version before it, under one the caller reads.
    The key answers as one with no head, as the exact read answers it, with no link read.
    Fails when the open-axis read takes ClickHouse's head: the answer then serves the older
    version and the turn its id links to a caller the revision's label leaves out."""
    authority = _Authority([_AUTHORITY_HEAD], readable={3})
    ch = _open_axis_under_the_authority(monkeypatch, authority)
    work = request_work.RequestWork()
    with request_work.bind(work):
        out = await handle_memory_evidence(
            MemoryEvidenceInput(
                org="o",
                namespace="ns",
                agent="a",
                user_id=user_id,
                session_id=session_id,
                memory_key="k",
            )
        )
    assert [(it.evidence_id, it.content) for it in out.items] == []
    assert out == MemoryEvidenceOutput(found=False)
    # A head the caller is not served is noted for none of its audit rows.
    assert work.row_labels == {} and not work.labelled_noted
    assert [c[:2] for c in authority.calls] == [(("o", "ns", "a", user_id, session_id), ["k"])]
    # The statements are those of a key with no head: ClickHouse is read for no head and
    # no link, so they do not tell the hidden revision is there.
    assert ch.calls == []


@pytest.mark.asyncio
async def test_an_open_axis_read_under_the_postgres_authority_serves_the_authoritys_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller who reads the revision's label set is served the authority's head, its
    value, id and links where it is stored, and its trust fields from its key there.
    Fails when the read serves ClickHouse's older version."""
    authority = _Authority([_AUTHORITY_HEAD], readable={3, 9})
    ch = _open_axis_under_the_authority(monkeypatch, authority)
    trusted: list[tuple[Any, ...]] = []

    async def apply_page_trust(org: str, pairs: Any, **_: Any) -> None:
        trusted.extend(
            tuple(r[c] for c in ("namespace", "session_id", "memory_key", "label_set_id"))
            for _m, r in pairs
        )

    monkeypatch.setattr(evidence_reads, "apply_page_trust", apply_page_trust)
    out = await handle_memory_evidence(
        MemoryEvidenceInput(
            org="o", namespace="ns", agent="a", user_id="u", session_id="*", memory_key="k"
        )
    )
    assert (out.found, out.value) == (True, "The deploy key rotates monthly.")
    assert out.memory_id == "mem-k"
    assert [(it.evidence_id, it.content) for it in out.items] == [
        ("e9", "Ops rotates the deploy key.")
    ]
    assert _key_heads_read(ch) == []
    (links,) = [c for c in ch.calls if "mid" in c]
    assert (links["linked"], links["mid"]) == (["ns", "ns~derived"], "mem-k")
    # The authority's head, as it is stored, judges its links (`named_memories.rows_term`).
    assert (links["rows"], links["ns"]) == ([("a", "u", "s2", "k")], "ns~derived")
    assert trusted == [("ns~derived", "s2", "k", 9)]


@pytest.mark.asyncio
async def test_an_open_axis_read_under_the_postgres_authority_keeps_to_the_requests_read_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token bounded to one user and session reads the authority's head inside that
    bound, with no requested version. Fails when the read passes the authority another
    scope, such as the whole namespace, which would find another user's head of the key,
    or lets in a version an open publication request names, which ClickHouse's open-axis
    read leaves out."""
    authority = _Authority([_AUTHORITY_HEAD], readable={3, 9})
    _open_axis_under_the_authority(monkeypatch, authority)
    bound = ReadFilters(scope="own_session", user_id="u", session_id="s2")
    monkeypatch.setattr(evidence_reads, "request_scope", lambda: bound)
    out = await handle_memory_evidence(
        MemoryEvidenceInput(
            org="o", namespace="ns", agent="a", user_id="u", session_id="*", memory_key="k"
        )
    )
    assert authority.calls == [(("o", "ns", "a", "u", "*"), ["k"], bound)]
    # With no requested version, as ClickHouse's open-axis read takes none.
    assert authority.requested == [False]
    assert (out.found, out.memory_id) == (True, "mem-k")


@pytest.mark.asyncio
async def test_an_open_axis_read_the_authority_does_not_answer_serves_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed read of the authority's head fails the call, as a failed exact read does,
    with no link read. Fails when the read falls back to ClickHouse's head."""
    authority = _Authority([_AUTHORITY_HEAD], readable={3})
    ch = _open_axis_under_the_authority(monkeypatch, authority)

    async def down(*_: Any, **__: Any) -> dict[str, dict[str, Any]]:
        raise BackendUnavailableError("the authority could not be read")

    monkeypatch.setattr(pg_memory, "heads_for_identity", down)
    with pytest.raises(BackendUnavailableError):
        await handle_memory_evidence(
            MemoryEvidenceInput(org="o", namespace="ns", agent="a", user_id="*", memory_key="k")
        )
    assert ch.calls == []


@pytest.mark.asyncio
async def test_the_authoritys_open_axis_read_opens_a_starred_axis_and_matches_a_dash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The authority's read takes the key under the agent named, any user for a `*` one,
    and session `-` as written, as ClickHouse's open-axis read does. Fails when it reads
    the user `*` as written, which no row holds, or opens the session `-`."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    asked = MemoryEvidenceInput(
        org="o", namespace="ns", agent="a", user_id="*", session_id="-", memory_key="k"
    )
    assert await evidence_reads._key_head(None, asked, WHOLE_NAMESPACE) is None
    ((sql, args),) = sent
    assert args[:4] == ("o", ["k"], "a", "-")
    assert "AND agent = $3 AND session_id = $4" in sql and "user_id =" not in sql


class _SourceAuthority:
    """The Postgres authority's heads of the source memories a derived row's links cite:
    each live one that is not `high` and that the caller's label scope reads (`readable`),
    as its statement selects them."""

    def __init__(self, heads: list[dict[str, Any]], readable: set[int]) -> None:
        self.heads, self.readable = heads, readable
        self.calls: list[tuple[str, str, list[str], ReadFilters]] = []

    async def source_heads_by_ids(
        self, org: str, namespace: str, ids: list[str], *, scope: ReadFilters
    ) -> list[dict[str, Any]]:
        self.calls.append((org, namespace, list(ids), scope))
        return [
            h for h in self.heads if h["memory_id"] in ids and h["label_set_id"] in self.readable
        ]


def _source_head(mid: str, key: str, value: str, **over: Any) -> dict[str, Any]:
    """The authority's head of source memory `mid` at `key`, stored in the target."""
    return {
        "org": "o",
        "namespace": "ns",
        "agent": "a",
        "user_id": "u",
        "session_id": "s1",
        "memory_key": key,
        "memory_id": mid,
        "version": 2,
        "content_sha256": f"h-{mid}",
        "value": value,
        "created_at": datetime(2026, 9, 3),
        "sensitivity": "",
        "source_class": "",
        "input_namespaces": [],
        "label_set_id": 0,
        "reach_removed": [],
        **over,
    }


# A derived row's links to its three sources, which ClickHouse still holds as they were
# before the authority committed: `s-gone` since deleted, `s-high` since marked `high`, and
# `s-live` since revised.
_SOURCE_LINKS = [
    {"eid": mid, "support_type": "derived_from", "char_start": 0, "char_end": 0}
    for mid in ("s-gone", "s-high", "s-live")
]
_CH_SOURCES = [
    _ch_source(mid, key, value, datetime(2026, 9, 1), "")
    for mid, key, value in (
        ("s-gone", "dog_rex", "User has a dog named Rex."),
        ("s-high", "dog_vet", "Max sees the vet on Main Street."),
        ("s-live", "dog_max", "User has a dog named Max."),
    )
]


def _derived_under_the_authority(
    monkeypatch: pytest.MonkeyPatch,
    authority: _SourceAuthority | None,
    links: list[dict[str, Any]] = _SOURCE_LINKS,
) -> _FakeCH:
    """A key read of a derived row under the Postgres authority, with ClickHouse holding
    its `links` and `_CH_SOURCES`, and the authority's source heads read from `authority`,
    or with None through `pg_memory.source_heads_by_ids`."""
    ch = _FakeCH(links=links, evidence=[], memories=_CH_SOURCES)

    async def derived(identity: Any, key: str, **kw: Any) -> Any:
        return _DerivedRow()

    async def untrusted(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(evidence_reads, "apply_page_trust", untrusted)
    monkeypatch.setattr(memory_repo, "get_by_key", derived)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    if authority is not None:
        monkeypatch.setattr(pg_memory, "source_heads_by_ids", authority.source_heads_by_ids)
    return ch


def _sources_read_from_clickhouse(ch: _FakeCH) -> list[dict[str, Any]]:
    """The ClickHouse statements that read the source memories by id."""
    return [c for c in ch.calls if "ids" in c and "s-live" in c["ids"]]


@pytest.mark.asyncio
async def test_a_derived_rows_sources_under_the_postgres_authority_are_the_authoritys_heads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a derived row's sources are the authority's heads by
    id: the source it deleted and the one it marked `high` answer as sources with no row,
    and the one it revised with the revision's text and class. Fails when the sources are
    read from ClickHouse, which still serves the deleted source's text and the `high`
    one's until it catches up with the authority."""
    revised = _source_head(
        "s-live", "dog_max", "User has two dogs, Max and Bowie.", source_class="imported"
    )
    authority = _SourceAuthority([revised], readable={0})
    ch = _derived_under_the_authority(monkeypatch, authority)
    bound = ReadFilters(scope="own_session", user_id="u", session_id="s1")
    monkeypatch.setattr(evidence_reads, "request_scope", lambda: bound)
    out = await handle_memory_evidence(
        MemoryEvidenceInput(org="o", namespace="ns", agent="a", memory_key="consolidated:dogs")
    )
    assert [(it.evidence_id, it.role, it.content, it.source_class) for it in out.items] == [
        ("s-live", "memory", "[dog_max] User has two dogs, Max and Bowie.", "imported"),
        ("s-gone", "", "", ""),
        ("s-high", "", "", ""),
    ]
    assert out.derived == 3
    assert authority.calls == [("o", "ns", ["s-gone", "s-high", "s-live"], bound)]
    assert _sources_read_from_clickhouse(ch) == []


# A source memory's id, as the authority's statement binds ids, and a derived row's link to it.
_SOURCE_ID = "00000000-0000-4000-8000-0000000000b1"
_SOURCE_ID_LINK = {
    "eid": _SOURCE_ID,
    "support_type": "derived_from",
    "char_start": 0,
    "char_end": 0,
}
# The shadow term of a Postgres label condition: a name and the label sets read under it.
_SHADOW_TERM = re.compile(
    r"namespace = \$(\d+)::text AND \(row->>'label_set_id'\)::numeric = ANY\(\$(\d+)::numeric\[\]\)"
)


def _authority_answering(
    monkeypatch: pytest.MonkeyPatch, heads: list[dict[str, Any]]
) -> list[tuple[str, tuple[Any, ...]]]:
    """`pg.fetch` answering the authority's statement from `heads` by the label condition it
    binds, as Postgres would: a head of a name bound whole (`namespace = ANY(...)`), or of a
    name bound with label sets, under one of them. The statements sent."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        # No other term lets a row in: no requested version and no row of the caller's own.
        assert "unnest(" not in sql and "row->>'actor'" not in sql
        whole = {
            name
            for i in re.findall(r"namespace = ANY\(\$(\d+)::text\[\]\)", sql)
            for name in args[int(i) - 1]
        }
        sets = {args[int(n) - 1]: set(args[int(m) - 1]) for n, m in _SHADOW_TERM.findall(sql)}
        return [
            {
                **{col: h[col] for col in TYPED_HEAD_FIELDS},
                "row": sealed(pg_memory.encode_row(h)),
                "content_key": CONTENT_KEY,
            }
            for h in heads
            if h["namespace"] in whole or h["label_set_id"] in sets.get(h["namespace"], ())
        ]

    monkeypatch.setattr(pg, "fetch", fetch)
    return sent


@pytest.mark.asyncio
async def test_a_derived_rows_hidden_source_answers_as_a_missing_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under a label scope that reads label set 7 of the shadow and not set 9, the
    authority's statement of source heads (`pg_memory.source_heads_by_ids`) admits no head
    of set 9: a source stored there answers exactly as one the authority does not hold, with
    the same answer, the same statements and no note for the call's audit rows, while a
    source of set 7 is served and noted. Fails when the statement lets set 9 in, or when
    the hidden source's text, a statement of its own or its label reaches the call."""

    async def load(_org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        assert targets == ("ns",)
        return label_scope.LabelScope(targets=("ns",), org="o", shadows={"ns~derived": (7,)})

    monkeypatch.setattr(label_scope, "_loader", load)

    async def read(heads: list[dict[str, Any]]) -> tuple[Any, ...]:
        sent = _authority_answering(monkeypatch, heads)
        ch = _derived_under_the_authority(monkeypatch, None, [_SOURCE_ID_LINK])
        work = request_work.RequestWork()
        with request_work.bind(work):
            out = await handle_memory_evidence(
                MemoryEvidenceInput(
                    org="o", namespace="ns", agent="a", memory_key="consolidated:dogs"
                )
            )
        return out, ch.calls, sent, work.row_labels, work.labelled_noted

    def stored_under(label_set: int) -> dict[str, Any]:
        said = "Max is on payroll's leave list."
        return _source_head(
            _SOURCE_ID, "dog_max", said, namespace="ns~derived", label_set_id=label_set
        )

    hidden_read, missing_read = await read([stored_under(9)]), await read([])
    assert hidden_read == missing_read
    out, _, sent, labels, noted = hidden_read
    assert [(it.evidence_id, it.content) for it in out.items] == [(_SOURCE_ID, "")]
    assert len(sent) == 1 and (labels, noted) == ({}, False)
    out, _, _, labels, noted = await read([stored_under(7)])
    assert [it.content for it in out.items] == ["[dog_max] Max is on payroll's leave list."]
    assert noted and (("o", "ns", _SOURCE_ID) in labels)


@pytest.mark.asyncio
async def test_a_high_rows_evidence_read_is_audited(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the read of a `high` row writes no audit row, or does not tell the trust
    read that it serves the value (`serves_high_value`), so the row's people are left out
    as a listing leaves them out."""
    from server.observability import audit

    class _HighRow(_Row):
        sensitivity = "high"

    async def fake_get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        return _HighRow()

    audits: list[str] = []

    async def fake_emit(event: str, **kw: Any) -> None:
        audits.append(f"{event}:{kw['subject']['memory_key']}")

    told: list[dict[str, Any]] = []

    async def apply_page_trust(org: str, pairs: Any, **kw: Any) -> None:
        told.append(kw)

    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _FakeCH(links=[], evidence=[]))
    monkeypatch.setattr(audit, "emit", fake_emit)
    monkeypatch.setattr(evidence_reads, "apply_page_trust", apply_page_trust)
    out = await handle_memory_evidence(
        MemoryEvidenceInput(org="o", namespace="ns", agent="a", memory_key="vault")
    )
    assert out.found and audits == ["memory.sensitive_read:vault"]
    assert [kw.get("serves_high_value") for kw in told] == [True]


@pytest.mark.asyncio
async def test_a_high_decisions_evidence_read_serves_its_people_and_check_flags(
    monkeypatch: pytest.MonkeyPatch,
    trust_reads: SimpleNamespace,  # noqa: F811
    records: SimpleNamespace,  # noqa: F811
) -> None:
    """The handler over a `high` mined decision whose record names its people and whose
    edge flags a word of its outcome: the read serves the value and writes an audit row.
    Fails when it serves the value without the decision's people, its check flags or the
    class its record is read by, or writes no audit row."""
    from server.observability import audit

    row = _minuted(trust_reads, records, "high")
    said = "Ship the beta on the 18th"
    head = SimpleNamespace(**{**row, "value": said, "source_class": "derived"})

    async def fake_get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        return head

    audits: list[str] = []

    async def fake_emit(event: str, **kw: Any) -> None:
        audits.append(f"{event}:{kw['subject']['memory_key']}")

    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _FakeCH(links=[], evidence=[]))
    monkeypatch.setattr(audit, "emit", fake_emit)
    asked = {"namespace": row["namespace"], "agent": row["agent"], "memory_key": row["memory_key"]}
    out = await handle_memory_evidence(MemoryEvidenceInput(org="o", **asked))
    assert (out.found, out.value) == (True, said)
    assert (_words(out), out.source_class) == (_WORDS, "external")
    assert audits == [f"memory.sensitive_read:{row['memory_key']}"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("sensitivity", "shape"), [("high", "audited"), ("", "")])
async def test_an_evidence_read_is_held_to_the_audited_budget_only_when_it_audits(
    monkeypatch: pytest.MonkeyPatch, sensitivity: str, shape: str
) -> None:
    from server.observability import audit

    row = _Row()
    row.sensitivity = sensitivity

    async def fake_get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        return row

    async def fake_emit(event: str, **kw: Any) -> None:
        return None

    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _FakeCH(links=[], evidence=[]))
    monkeypatch.setattr(audit, "emit", fake_emit)
    note_budget_shape("")
    await handle_memory_evidence(
        MemoryEvidenceInput(org="o", namespace="ns", agent="a", memory_key="vault")
    )
    assert current_budget_shape() == shape


# --- the turn each evidence item opens ------------------------------------------------


def _turn_ch(conversations: list[dict[str, Any]], **evidence: Any) -> _FakeCH:
    """One cited link to one captured turn of session `s1`, whose metadata names `u-1`."""
    row = {
        "eid": "e1",
        "role": "user",
        "observed_at": datetime(2026, 9, 12, 10, 0),
        "content": "Fix the flaky test in ingest.",
        "ev_session": "s1",
        "turn_id": "u-1",
        **evidence,
    }
    link = {"eid": "e1", "support_type": "extracted_from", "char_start": 0, "char_end": 0}
    return _FakeCH(links=[link], evidence=[row], conversations=conversations)


def _every_session(read: list[str]) -> Callable[[str], Reach]:
    """A reach that reads every session, and lists in `read` each namespace it was read
    for: a read that takes no reach leaves `read` as it was."""

    def reach(namespace: str) -> Reach:
        read.append(namespace)
        return everyone(namespace)

    return reach


async def _evidence_item(
    monkeypatch: pytest.MonkeyPatch, ch: _FakeCH, reach: Callable[[str], Reach] = everyone
) -> Any:
    async def fake_get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        return _Row()

    async def fake_reach(org: str, namespaces: list[str]) -> Reach:
        assert org == "o" and namespaces == ["ns"]
        return reach(*namespaces)

    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(evidence_turns, "session_reach", fake_reach)
    out = await handle_memory_evidence(
        MemoryEvidenceInput(org="o", namespace="ns", agent="a", memory_key="flaky_test")
    )
    (item,) = out.items
    return item


@pytest.mark.asyncio
async def test_evidence_item_carries_thread_and_msg(monkeypatch: pytest.MonkeyPatch) -> None:
    # The thread is the evidence row's own session_id, the turn its metadata msg_id.
    ch = _turn_ch([{"thread_id": "s1", "msg_id": "u-1"}, {"thread_id": "s1", "msg_id": "a-2"}])
    item = await _evidence_item(monkeypatch, ch)
    assert (item.thread_id, item.msg_id, item.recorded) == ("s1", "u-1", True)
    assert item.content == "Fix the flaky test in ingest."
    probe = ch.calls[-1]
    # The namespace is bound as the request's label condition (`label_scope`).
    assert probe["org"] == "o" and probe["ls_t0"] == "ns"
    assert probe["tids"] == ["s1"] and probe["mids"] == ["u-1"]


@pytest.mark.asyncio
async def test_unrecorded_thread_no_link(monkeypatch: pytest.MonkeyPatch) -> None:
    # Not recorded, deleted, or another session's thread: the excerpt only.
    item = await _evidence_item(monkeypatch, _turn_ch([{"thread_id": "s2", "msg_id": "u-1"}]))
    assert (item.thread_id, item.msg_id, item.recorded) == ("", "", False)
    assert item.content == "Fix the flaky test in ingest."


@pytest.mark.asyncio
async def test_tombstoned_message_keeps_thread_only(monkeypatch: pytest.MonkeyPatch) -> None:
    item = await _evidence_item(monkeypatch, _turn_ch([{"thread_id": "s1", "msg_id": "a-2"}]))
    assert (item.thread_id, item.msg_id, item.recorded) == ("s1", "", True)


@pytest.mark.asyncio
async def test_n1_row_without_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    # A row an older build wrote names no turn: the thread alone, probed with no pair.
    ch = _turn_ch([{"thread_id": "s1", "msg_id": "u-1"}], turn_id="")
    item = await _evidence_item(monkeypatch, ch)
    assert (item.thread_id, item.msg_id, item.recorded) == ("s1", "", True)
    assert ch.calls[-1]["mids"] == []


@pytest.mark.asyncio
async def test_sessionless_row_probes_no_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    # The identity default '-' names no conversation, even one recorded under that id, so
    # the item says nothing of one; and a reach that could not be read is no degradation
    # of an answer with no thread.
    def unread(_namespace: str) -> Reach:
        raise BackendUnavailableError("the namespace directory could not be read")

    ch = _turn_ch([{"thread_id": "-", "msg_id": "u-1"}], ev_session="-")
    degradations.begin()
    item = await _evidence_item(monkeypatch, ch, unread)
    assert (item.thread_id, item.msg_id, item.recorded) == ("", "", None)
    assert not any("tids" in call for call in ch.calls)
    assert degradations.current() == []


@pytest.mark.asyncio
async def test_unread_evidence_row_says_nothing_of_a_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A link whose evidence row is not served (tombstoned, or another session's under a
    # bounded token) has no session to name, so the item says none is missing.
    link = {"eid": "e1", "support_type": "extracted_from", "char_start": 0, "char_end": 0}
    item = await _evidence_item(monkeypatch, _FakeCH(links=[link], evidence=[]))
    assert (item.content, item.thread_id, item.msg_id, item.recorded) == ("", "", "", None)


@pytest.mark.asyncio
async def test_thread_outside_session_reach_no_link(monkeypatch: pytest.MonkeyPatch) -> None:
    # A shared namespace that records no conversations: the caller opens only the threads
    # of turns it wrote, as conversation.get does, and an item names nothing else.
    theirs = [{"thread_id": "s1", "msg_id": "u-1", "writer": "w-them"}]
    item = await _evidence_item(monkeypatch, _turn_ch(theirs), mine_only)
    assert (item.thread_id, item.msg_id, item.recorded) == ("", "", False)
    assert item.content == "Fix the flaky test in ingest."
    # One turn of the caller's own opens the thread, but not another writer's turn in it.
    mixed = [*theirs, {"thread_id": "s1", "msg_id": "a-2"}]
    item = await _evidence_item(monkeypatch, _turn_ch(mixed), mine_only)
    assert (item.thread_id, item.msg_id, item.recorded) == ("s1", "", True)


@pytest.mark.asyncio
async def test_unread_directory_no_link(monkeypatch: pytest.MonkeyPatch) -> None:
    # Reach cannot be read: no item names a thread, the excerpts are still served, and
    # `degraded` says the links are missing, not that the session was never recorded.
    def unread(_namespace: str) -> Reach:
        raise BackendUnavailableError("the namespace directory could not be read")

    ch = _turn_ch([{"thread_id": "s1", "msg_id": "u-1"}])
    degradations.begin()
    item = await _evidence_item(monkeypatch, ch, unread)
    assert (item.thread_id, item.msg_id, item.recorded) == ("", "", False)
    assert item.content == "Fix the flaky test in ingest."
    assert not any("tids" in call for call in ch.calls)
    assert [n.split(" (")[0] for n in degradations.current()] == [
        "memory.evidence: turn_links_unread"
    ]


@pytest.mark.asyncio
async def test_failed_turn_read_no_link(monkeypatch: pytest.MonkeyPatch) -> None:
    # The turn read runs past its deadline: the excerpt is still served, no item names a
    # thread, and `degraded` says the links could not be read.
    ch = _turn_ch([{"thread_id": "s1", "msg_id": "u-1"}])
    read = ch.query_all

    async def query_all(sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if "FROM loom.conversations" in sql:
            raise BackendTimeoutError("read timed out", statement_class="read", timeout_s=30)
        return await read(sql, params)

    monkeypatch.setattr(ch, "query_all", query_all)
    degradations.begin()
    item = await _evidence_item(monkeypatch, ch)
    assert (item.thread_id, item.msg_id, item.recorded) == ("", "", False)
    assert item.content == "Fix the flaky test in ingest."
    assert [n.split(" (")[0] for n in degradations.current()] == [
        "memory.evidence: turn_links_unread"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "narrowed",
    [
        ReadFilters(scope="own_user", user_id="u1", session_id=None),
        ReadFilters(scope="own_session", user_id="u1", session_id="s1"),
    ],
)
async def test_narrowed_scope_no_link(
    monkeypatch: pytest.MonkeyPatch, narrowed: ReadFilters
) -> None:
    # A token bounded below the namespace gets no link to a recorded thread every reader
    # of the namespace opens, and its read reads no reach and sends no probe.
    from server.memory.app import evidence_reads

    read: list[str] = []
    monkeypatch.setattr(evidence_reads, "request_scope", lambda: narrowed)
    ch = _turn_ch([{"thread_id": "s1", "msg_id": "u-1"}])
    item = await _evidence_item(monkeypatch, ch, _every_session(read))
    assert (item.thread_id, item.msg_id, item.recorded) == ("", "", False)
    assert read == [] and not any("tids" in call for call in ch.calls)


@pytest.mark.asyncio
async def test_a_read_for_an_audience_gets_no_link(monkeypatch: pytest.MonkeyPatch) -> None:
    # A read for an audience that narrows it holds the rows of no one user, a scope
    # bounded below the namespace: the excerpt of a recorded thread every reader of the
    # namespace opens is served with no link, and the read reads no reach and sends no
    # probe. Read for the caller alone, the same item links its thread and its turn.
    read: list[str] = []
    recorded = [{"thread_id": "s1", "msg_id": "u-1"}]
    alone = await _evidence_item(monkeypatch, _turn_ch(recorded), _every_session(read))
    assert (alone.thread_id, alone.msg_id, alone.recorded) == ("s1", "u-1", True)
    assert read == ["ns"]
    ch = _turn_ch(recorded)
    with read_for_a_group("o"):
        item = await _evidence_item(monkeypatch, ch, _every_session(read))
    assert (item.thread_id, item.msg_id, item.recorded) == ("", "", False)
    assert item.content == "Fix the flaky test in ingest."
    assert read == ["ns"] and not any("tids" in call for call in ch.calls)


@pytest.mark.asyncio
async def test_long_turn_ids_are_bound_in_slices(monkeypatch: pytest.MonkeyPatch) -> None:
    # One session can carry every turn of a page, each id up to 200 characters: no bound
    # list outgrows one parameter, each turn is asked once, and a turn id another thread
    # holds opens no turn of the thread it was not asked of.
    long = "s" * 450
    ids = {f"{i:03d}" + "é" * 197 for i in range(200)}
    held = [{"thread_id": long, "msg_id": m} for m in [*ids, "x"]]
    ch = _FakeCH(links=[], evidence=[], conversations=[*held, {"thread_id": "s2", "msg_id": "y"}])
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    turns = {long: ids, "s2": {"x"}}
    reach = everyone("ns")
    assert await conversations_app.readable_turns("o", "ns", turns, WHOLE_NAMESPACE, reach) == {
        long: ids,
        "s2": set(),
    }
    bound = [call for call in ch.calls if "tids" in call]
    assert len(bound) > 1
    assert all(ch_params.fits(call["tids"]) and ch_params.fits(call["mids"]) for call in bound)
    assert sorted(m for call in bound for m in call["mids"]) == sorted([*ids, "x"])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_key_read_serves_a_newer_conflicted_row_over_an_older_active_one() -> None:
    """Under `*` axes three identities hold `k`: an older `active` row, a newer
    `conflicted` one and the newest, `superseded`. Fails when the read prefers `active`
    to `conflicted`, which is served as well, or serves the retired row."""
    rows = ", ".join(
        f"('o', 'n', '{agent}', '-', '-', '00000000-0000-0000-0000-00000000000{n}', 'k', "
        f"'semantic', 'text {n}', '{status}', {n}, '2026-01-0{n} 00:00:00')"
        for n, agent, status in ((1, "a", "active"), (2, "b", "conflicted"), (3, "c", "superseded"))
    )
    ch = LocalCH(
        ddl("memory"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_id, "
        f"memory_key, memory_type, value, status, version, created_at) VALUES {rows}",
    )
    asked = MemoryEvidenceInput(
        org="o", namespace="n", agent="*", user_id="*", session_id="*", memory_key="k"
    )
    hit = await evidence_reads._key_head(ch, asked, WHOLE_NAMESPACE)
    assert hit is not None and hit["agent"] == "b"


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("newer", "served"), [("ns", "ns"), ("ns~derived", "ns~derived"), ("", "ns")]
)
async def test_clickhouses_source_read_serves_the_newer_head_of_an_id_held_under_both_names(
    monkeypatch: pytest.MonkeyPatch, newer: str, served: str
) -> None:
    """A source held live under the target and, under a label set the caller reads, its
    shadow (a person's kept version keeps the shared row's id) answers with its newer head
    alone, whichever name holds it, and at one version (`newer` '') with the target's, as
    the authority's read picks it. Fails when the read returns both heads: the answer then
    keeps whichever came last, and the target's sorts first, so a newer one there gives
    way to the shadow's older one; or when a tie is left to the order rows come in."""
    from server.core import label_scope
    from server.core.label_scope import LabelScope

    mid = "00000000-0000-0000-0000-0000000000a1"
    rows = ", ".join(
        f"('o', '{name}', 'a', '-', '-', '{mid}', 'k', 'semantic', 'text in {name}', "
        f"{2 if name == newer else 1}, {label}, '2026-01-01 00:00:00')"
        for name, label in (("ns", 0), ("ns~derived", 9))
    )
    ch = LocalCH(
        ddl("memory"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_id, "
        f"memory_key, memory_type, value, version, label_set_id, created_at) VALUES {rows}",
    )

    async def load(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=("ns",), org="o", shadows={"ns~derived": (9,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    asked = MemoryEvidenceInput(org="o", namespace="ns", agent="a", memory_key="digest")
    heads = await evidence_reads._source_heads(ch, asked, [mid], WHOLE_NAMESPACE)
    assert [(h["memory_id"], h["namespace"], h["value"]) for h in heads] == [
        (mid, served, f"text in {served}")
    ]
