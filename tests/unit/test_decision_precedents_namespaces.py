"""`decision.precedents` over named namespaces: each one the caller can read is searched
beside the call's own, the rows are merged by similarity and cut to `top_k` in all, and
each row names its namespace and the record version it reads."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest

from server.auth import authz
from server.core import request_work
from server.core.errors import AuthInsufficientError
from server.core.label_scope import ItemRef
from server.memory.api.models_decision import DecisionPrecedentsInput
from server.memory.app import decision as h
from server.memory.app import kind_records
from server.memory.domain.search_types import Looked
from server.memory.store import DecisionRecord
from server.observability import budget_shape, degradations
from tests.unit.ch_fake import RecordingCH

# Each namespace's decisions as its search ranks them: (key, similarity).
HITS = {
    "n": [("decision:a", 0.91), ("decision:b", 0.62)],
    "team": [("decision:c", 0.88), ("decision:d", 0.40)],
    "ops": [("decision:e", 0.75)],
}


@pytest.fixture
def searched(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The namespaces searched, in order; every key has an active record whose version id
    names the namespace and the key."""
    import server.memory.app.search as msearch

    asked: list[str] = []

    async def search(inp: Any) -> Any:
        asked.append(inp.namespace)
        assert inp.namespace_scope == "this" and inp.memory_type == "decision"
        hits = [SimpleNamespace(memory_key=k, similarity=s) for k, s in HITS[inp.namespace]]
        return SimpleNamespace(
            results=hits,
            embedding_model=f"fake-{inp.namespace}",
            _settled_input=inp,
            _looked=Looked(),
        )

    def records(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "memory_key": key,
                "rid": f"rid-{params['ls_t0']}-{key}",
                "record_json": json.dumps({"category": "deploy", "scenario": key, "outcome": "o"}),
                "valid_at": None,
                "created_at": datetime(2026, 1, 1),
                "identity_agent": "a",
                "user_id": "-",
                "session_id": "-",
                "proposed": False,
            }
            for key in params["keys"]
        ]

    async def heads(idents: Any) -> dict[Any, Any]:
        # The writer's live row of each record, a recorded decision.
        return {
            ident: SimpleNamespace(
                memory_id=f"id-{ident[1]}-{ident[5]}",
                version=1,
                memory_type="decision",
                namespace=ident[1],
                agent=ident[2],
                user_id=ident[3],
                session_id=ident[4],
                memory_key=ident[5],
                value="o",
                source_resource_id="",
                source_class="",
            )
            for ident in idents
        }

    monkeypatch.setattr(msearch, "handle_memory_search", search)
    monkeypatch.setattr(kind_records, "memory_rows_by_identity_keys", heads)
    RecordingCH().on("FROM loom.memory_records FINAL", records).install(
        monkeypatch, "server.memory.app.decision"
    )
    return asked


async def _precedents(**over: Any) -> Any:
    body: dict[str, Any] = {"org": "o", "namespace": "n", "query": "roll back the image"}
    return await h.handle_decision_precedents(DecisionPrecedentsInput(**{**body, **over}))


@pytest.mark.asyncio
async def test_named_namespaces_merge_by_similarity_to_top_k_in_all(searched: list[str]) -> None:
    out = await _precedents(namespaces=["team", "ops", "n"], top_k=3)
    assert searched == ["n", "team", "ops"], "the call's own first, each one once"
    rows = [(p.memory_key, p.namespace, p.similarity) for p in out.precedents]
    assert rows == [
        ("decision:a", "n", pytest.approx(0.91)),
        ("decision:c", "team", pytest.approx(0.88)),
        ("decision:e", "ops", pytest.approx(0.75)),
    ]
    assert [p.record_id for p in out.precedents] == [
        "rid-n-decision:a",
        "rid-team-decision:c",
        "rid-ops-decision:e",
    ]
    assert out.embedding_model == "fake-n"


@pytest.mark.asyncio
async def test_without_names_only_the_calls_namespace_is_read(searched: list[str]) -> None:
    out = await _precedents()
    assert searched == ["n"]
    assert [(p.memory_key, p.namespace) for p in out.precedents] == [
        ("decision:a", "n"),
        ("decision:b", "n"),
    ]


@pytest.mark.asyncio
async def test_an_unreadable_named_namespace_is_refused_before_any_search(
    searched: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check(auth: Any, role: Any, *, org: str, namespace: str) -> None:
        if namespace == "secret":
            raise PermissionError("no grant on secret")

    monkeypatch.setattr(authz, "check_authorized", check)
    with pytest.raises(AuthInsufficientError):
        await _precedents(namespaces=["team", "secret"])
    assert searched == []


@pytest.mark.asyncio
async def test_every_namespace_searched_counts_on_one_scan_slot_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.memory.app.search as msearch
    from server.core import scan_slots
    from server.settings import settings

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    accounts: list[Any] = []

    async def search(inp: Any) -> Any:
        # As the search handler does: a claim opened here would be the namespace's own.
        with scan_slots.counting(inp.org):
            accounts.append(scan_slots.ACCOUNT.get())
        return SimpleNamespace(results=[], embedding_model="fake")

    monkeypatch.setattr(msearch, "handle_memory_search", search)
    await _precedents(namespaces=["team", "ops"])
    assert len(accounts) == 3 and accounts[0] is not None
    assert all(a is accounts[0] for a in accounts)


@pytest.mark.asyncio
@pytest.mark.parametrize(("names", "shape"), [([], ""), (["n"], ""), (["team"], "namespaces")])
async def test_the_budget_shape_is_noted_only_for_more_than_one_namespace(
    searched: list[str], names: list[str], shape: str
) -> None:
    budget_shape.note_budget_shape("")
    await _precedents(namespaces=names)
    assert budget_shape.current_budget_shape() == shape


def test_at_most_ten_named_namespaces() -> None:
    body = {"org": "o", "namespace": "n", "query": "q"}
    DecisionPrecedentsInput(**body, namespaces=[f"ns{i}" for i in range(10)])
    with pytest.raises(pydantic.ValidationError, match="at most 10"):
        DecisionPrecedentsInput(**body, namespaces=[f"ns{i}" for i in range(11)])


# The call's namespace's mirror, and two per-item decisions there: P governed by an item of
# list origin C1 that the caller's list refuses, Q by one of list origin C2 it admits.
MIRROR = "acl-0123456789abcdef01234567"
P, Q = "decision:p~1111111111111111", "decision:q~1111111111111111"
ITEMS = {P: "slack://T1/C1/1.1#s1", Q: "slack://T1/C2/2.2#s1"}
# A later item of Q's list origin, which the caller's list was not checked for.
SIBLING = "slack://T1/C2/3.3#s1"


@pytest.fixture
def per_item(searched: list[str], monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """The call's namespace `n` holds a live mirror whose decisions (key -> governing item)
    the caller's lists admit as `admitted_copies` answers; each record read there is in
    `judged`, and a read named in `fail` raises."""
    from server.memory.app import decision_mirror

    HITS[MIRROR] = [(P, 0.95), (Q, 0.93)]
    world: dict[str, Any] = {"judged": [], "fail": ""}

    def failing(read: str) -> None:
        if world["fail"] == read:
            raise RuntimeError(f"{read} failed")

    async def item_mirrors(org: str, collections: list[str]) -> dict[str, str]:
        assert collections == ["n"]
        failing("registry")
        return {"n": MIRROR}

    async def records(org: str, namespace: str, keys: list[str], **_: Any) -> list[Any]:
        assert namespace == MIRROR
        failing("records")
        world["judged"].append(sorted(keys))
        return [
            DecisionRecord(
                memory_key=k,
                record_json=json.dumps(
                    {"category": "deploy", "scenario": k, "outcome": "o", "scope": "C"}
                    | {"origin_item": ITEMS[k]}
                ),
                created_at=datetime(2026, 1, 1),
                proposed=False,
                record_id=f"rid-admitted-{k}",
                identity=("a", "-", "-"),
            )
            for k in keys
        ]

    async def holds(org: str, namespace: str, **_: Any) -> bool:
        assert namespace == MIRROR
        failing("probe")
        return True

    async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
        assert namespaces == ["n"]
        return SimpleNamespace(marked=True, failed=False, unread=False)

    async def admitted_copies(plan: Any, namespace: str, copies: list[Any]) -> list[Any]:
        return [
            SimpleNamespace(document={"namespace": m, "source_uri": uri})
            for m, uri in copies
            if uri == ITEMS[Q]
        ]

    monkeypatch.setattr(h.source_access, "serves_copies", lambda names: names == ["n"])
    monkeypatch.setattr(decision_mirror, "item_mirrors", item_mirrors)
    monkeypatch.setattr(decision_mirror, "active_decision_records", records)
    monkeypatch.setattr(decision_mirror, "any_decision_record", holds)
    monkeypatch.setattr(decision_mirror.source_access, "prepare", prepare)
    monkeypatch.setattr(decision_mirror.source_documents, "admitted_copies", admitted_copies)
    yield world
    del HITS[MIRROR]


@pytest.mark.asyncio
async def test_a_namespace_s_per_item_decisions_join_only_as_their_items_admit(
    searched: list[str], per_item: dict[str, Any]
) -> None:
    """Fails when a per-item decision of the call's namespace is served though its item's
    list does not admit the caller, names the mirror it lives in, counts against `top_k`
    before its admission, carries no `access`, or has its record read again after its
    admission read it."""
    out = await _precedents(top_k=2)
    assert sorted(searched) == sorted(["n", MIRROR])
    assert per_item["judged"] == [[P, Q]]
    rows = [(row.memory_key, row.namespace, row.access) for row in out.precedents]
    assert rows == [(Q, "n", "per_item"), ("decision:a", "n", "")]
    assert out.precedents[0].record_id == f"rid-admitted-{Q}"
    # The ids are opaque on a server; this fake builds them from the namespace.
    leaked = [
        (row.memory_key, field)
        for row in out.precedents
        for field, value in row.model_dump().items()
        if field not in ("memory_id", "record_id") and MIRROR in json.dumps(value, default=str)
    ]
    assert leaked == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("said_in", "kept"), [(ITEMS[Q], True), (SIBLING, False)])
async def test_a_per_item_quote_is_served_only_when_said_in_the_governing_item(
    per_item: dict[str, Any], monkeypatch: pytest.MonkeyPatch, said_in: str, kept: bool
) -> None:
    """Fails when a per-item decision serves the quote, speaker or link of a statement
    made in another item of its list origin, whose list the caller was not checked for, or
    the check flags that carry that statement's words and its recording's times."""
    from server.memory.api.models_trust import CheckFlagOut, QuoteOut
    from server.memory.app import decision_trust

    flag = CheckFlagOut(
        category="number",
        text="four",
        field="quote",
        quote_index=0,
        char_start=0,
        char_end=4,
        said_at=datetime(2026, 1, 1, 9, 30),
        offset_text="0:05 into the recording",
    )

    async def trust_fields(org: str, rows: Any, **_: Any) -> dict[str, Any]:
        return {
            str(r.memory_id): decision_trust.TrustFields(
                origin="meeting",
                check_flags=[flag],
                quote=QuoteOut(text="ship it", speaker="dana", link=f"https://example.com/{n}"),
                quote_source=(r.namespace, said_in if r.namespace == MIRROR else "doc"),
            )
            for n, r in enumerate(rows)
        }

    monkeypatch.setattr(decision_trust, "trust_fields", trust_fields)
    out = await _precedents(top_k=2)
    quoted = {row.memory_key: (row.quote is not None, row.check_flags) for row in out.precedents}
    assert quoted == {Q: (kept, [flag] if kept else []), "decision:a": (True, [flag])}


@pytest.mark.asyncio
async def test_no_exposure_row_names_a_per_item_decision(
    searched: list[str], per_item: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the mirror's search runs as a read of its own, which records a trace and
    an exposure row under the mirror naming every decision it ranked, the refused P
    included, or when a per-item precedent served (Q) is recorded as exposed under the
    call's namespace, whose admins read the ledger's counts and whom Q's item list may
    leave out."""
    import server.memory.app.search as msearch
    from server.memory.app import exposure_ledger

    exposed: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(
        exposure_ledger,
        "record_exposure",
        lambda **row: exposed.append((row["namespace"], row["keys"])),
    )
    merged: dict[str, bool] = {}
    search = msearch.handle_memory_search

    async def recorded(inp: Any) -> Any:
        merged[inp.namespace] = inp._merged_into_parent
        return await search(inp)

    monkeypatch.setattr(msearch, "handle_memory_search", recorded)
    out = await _precedents(top_k=2)
    assert Q in [row.memory_key for row in out.precedents]
    assert merged == {"n": False, MIRROR: True}
    assert exposed == []


@pytest.mark.asyncio
async def test_a_per_item_decision_the_answer_cuts_is_not_recorded_as_exposed(
    searched: list[str], per_item: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an admitted per-item decision that the namespace's own precedents push
    out of the answer's `top_k` is recorded as exposed, though no reader was served it."""
    from server.memory.app import exposure_ledger

    exposed: list[list[str]] = []
    monkeypatch.setattr(
        exposure_ledger, "record_exposure", lambda **row: exposed.append(row["keys"])
    )
    HITS[MIRROR] = [(P, 0.95), (Q, 0.5)]
    out = await _precedents(top_k=2)
    assert [row.memory_key for row in out.precedents] == ["decision:a", "decision:b"]
    assert per_item["judged"] == [[P, Q]] and exposed == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("q_similarity", "read"), [(0.93, {ItemRef(MIRROR, ITEMS[Q])}), (0.5, set())]
)
async def test_a_served_per_item_precedent_is_noted_as_a_read_of_its_item(
    searched: list[str], per_item: dict[str, Any], q_similarity: float, read: set[ItemRef]
) -> None:
    """Fails when a per-item precedent the answer serves leaves the run's record without
    its governing item, so what the reader writes from it reaches the namespace's readers
    that item's list does not admit; when a refused one (P), or an admitted one the
    answer's `top_k` cuts, is noted; or when the mirror is noted as a namespace, which
    would stand in place of the namespaces the answer names."""
    HITS[MIRROR] = [(P, 0.95), (Q, q_similarity)]
    with request_work.collect_served() as served:
        out = await _precedents(top_k=2)
    assert (Q in [row.memory_key for row in out.precedents]) is bool(read)
    assert served.items == read
    assert MIRROR not in served.namespaces


@pytest.mark.asyncio
async def test_a_failed_namespace_search_stops_the_per_item_read_before_any_exposure(
    searched: list[str], per_item: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failed search of the call's namespace propagates while the per-item
    read runs on, or any exposure is recorded for an answer never served."""
    import server.memory.app.search as msearch
    from server.memory.app import exposure_ledger

    exposed: list[list[str]] = []
    monkeypatch.setattr(
        exposure_ledger, "record_exposure", lambda **row: exposed.append(row["keys"])
    )
    ranking, stopped = asyncio.Event(), asyncio.Event()
    search = msearch.handle_memory_search

    async def searches(inp: Any) -> Any:
        if inp.namespace != MIRROR:
            await ranking.wait()
            raise RuntimeError("namespace search failed")
        ranking.set()
        try:
            await asyncio.sleep(10)
        finally:
            stopped.set()
        return await search(inp)

    monkeypatch.setattr(msearch, "handle_memory_search", searches)
    with pytest.raises(RuntimeError, match="namespace search failed"):
        await _precedents(top_k=2)
    assert stopped.is_set() and exposed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("supplement", [None, P, Q])
async def test_a_supplemental_match_does_not_change_a_vector_warning(
    searched: list[str],
    per_item: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    failed: bool,
    supplement: str | None,
) -> None:
    from server.memory.app import search

    original = search.handle_memory_search

    async def ranked(inp: Any) -> Any:
        out = await original(inp)
        if inp.namespace == MIRROR:
            out.results = [hit for hit in out.results if hit.memory_key == supplement]
            if failed:
                out._looked.failed.append(MIRROR)
        return out

    monkeypatch.setattr(search, "handle_memory_search", ranked)
    with degradations.scoped():
        out = await _precedents(top_k=2)
        expected = [Q, "decision:a"] if supplement == Q else ["decision:a", "decision:b"]
        assert [row.memory_key for row in out.precedents] == expected
        warning = "decision.precedents: item_decisions_dropped (vector_leg_empty)"
        assert degradations.current() == ([warning] if failed else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["registry", "records"])
async def test_a_failed_per_item_read_serves_the_namespace_s_own_precedents(
    searched: list[str],
    per_item: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    read: str,
) -> None:
    """Fails when a failed read of which mirror holds the namespace's per-item decisions,
    or of their records, fails the call instead of serving its own precedents."""
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda op, effect, *_: noted.append((op, effect)))
    per_item["fail"] = read
    out = await _precedents(top_k=2)
    assert [row.memory_key for row in out.precedents] == ["decision:a", "decision:b"]
    assert noted == [("decision.precedents", "item_decisions_dropped")]


@pytest.mark.asyncio
async def test_no_mirror_is_read_for_a_request_served_no_mirrored_copy(
    searched: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a request served no mirrored copy, as under an audience or with no
    per-item scope, pays a mirror read and search."""
    from server.memory.app import decision_mirror

    asked: list[list[str]] = []

    async def item_mirrors(org: str, collections: list[str]) -> dict[str, str]:
        asked.append(list(collections))
        return {}

    monkeypatch.setattr(h.source_access, "serves_copies", lambda names: False)
    monkeypatch.setattr(decision_mirror, "item_mirrors", item_mirrors)
    await _precedents(namespaces=["team"])
    assert asked == [[]] and searched == ["n", "team"]
