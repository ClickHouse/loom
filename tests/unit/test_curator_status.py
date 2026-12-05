"""curator.status: the proposal queue in counts and the facts that need a second look.

The handler is driven over a store that answers from lists, then its statements are run
on clickhouse-local against the real tables: a rule that lives in SQL (which rows count
as pending, filed or decided, which harm reports remain, which runs failed) is checked
where it lives.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from server.core.hashing import served_content_sha256
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_curator import (
    CuratorFinding,
    CuratorStatusInput,
    CuratorStatusOutput,
)
from server.memory.app import curator_status, finding_evidence
from server.memory.domain import curator as codes
from server.memory.store import curator as store
from server.memory.store import reads
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, view

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "o", "ns"


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _sha(n: int) -> str:
    return f"{n:064x}"


def _row(n: int, key: str, status: str = "active", sha: str | None = None) -> dict[str, Any]:
    """A memory row: what the store's by-key and tag reads return of it, the status the
    status read answers and those reads filter on, and the hash its live revision is
    cited with."""
    return {
        "id": _id(n),
        "memory_key": key,
        "sha": _sha(n) if sha is None else sha,
        "status": status,
    }


def _store(
    monkeypatch: pytest.MonkeyPatch,
    *,
    queue: tuple[int, int] = (0, 0),
    filed: int = 0,
    decided: int = 0,
    harmed: list[tuple[int, int]] | None = None,
    failed: list[tuple[str, int]] | None = None,
    rows: list[dict[str, Any]] | None = None,
    tagged: list[dict[str, Any]] | None = None,
    links: list[dict[str, Any]] | None = None,
) -> None:
    """Answer the handler's reads from lists: `harmed` as (row number, reports), `failed`
    as (key, failed runs that relied on it), `rows` as the rows the namespace holds."""
    live = rows or []

    async def proposal_queue(org: str, ns: str, **_: Any) -> dict[str, int]:
        return {"pending": queue[0], "oldest_days": queue[1]}

    async def proposals_filed(org: str, ns: str, **_: Any) -> int:
        return filed

    async def proposals_decided(org: str, ns: str, **_: Any) -> int:
        return decided

    async def harmed_ids(org: str, ns: str, *, limit: int, **_: Any) -> list[dict[str, Any]]:
        return [{"id": _id(n), "harm": harm} for n, harm in (harmed or [])][:limit]

    async def failed_keys(org: str, ns: str, *, limit: int, **_: Any) -> list[dict[str, Any]]:
        return [{"memory_key": key, "fails": n} for key, n in (failed or [])][:limit]

    async def statuses_by_ids(
        org: str, ns: str, ids: list[str], *, scope: Any
    ) -> list[dict[str, str]]:
        """The status of each id the namespace holds, whatever it is, as the status
        read answers."""
        assert scope == WHOLE_NAMESPACE
        return [
            {"memory_id": r["id"], "status": r["status"], "superseded_by": ""}
            for r in live
            if r["id"] in ids
        ]

    async def rows_by_key(
        org: str, ns: str, keys: list[str], *, statuses: tuple[str, ...], limit: int, **_: Any
    ) -> list[dict[str, Any]]:
        return [r for r in live if r["memory_key"] in keys and r["status"] in statuses][:limit]

    async def rows_tagged(
        org: str, ns: str, tag: str, *, statuses: tuple[str, ...], limit: int, **_: Any
    ) -> list[dict[str, Any]]:
        assert tag == "source-changed"
        return [r for r in (tagged or []) if r["status"] in statuses][:limit]

    async def stale_links(org: str, ns: str, *, limit: int) -> list[dict[str, Any]]:
        return (links or [])[:limit]

    async def revisions_for(
        org: str, ns: str, samples: list[dict[str, Any]], *, scope: Any
    ) -> dict[str, dict[str, Any]]:
        """The live revision of each row asked for by id, as `live_revisions` answers."""
        assert scope == WHOLE_NAMESPACE
        asked = {s["memory_id"] for s in samples}
        return {
            r["id"]: {
                "memory_id": r["id"],
                "memory_key": r["memory_key"],
                "content_sha256": r["sha"],
            }
            for r in live
            if r["id"] in asked
        }

    for name, fn in (
        ("proposal_queue", proposal_queue),
        ("proposals_filed", proposals_filed),
        ("proposals_decided", proposals_decided),
        ("harmed", harmed_ids),
        ("failed_keys", failed_keys),
        ("rows_by_key", rows_by_key),
        ("rows_tagged", rows_tagged),
    ):
        monkeypatch.setattr(store, name, fn)
    monkeypatch.setattr(curator_status, "statuses_by_ids", statuses_by_ids)
    monkeypatch.setattr(curator_status, "stale_links", stale_links)
    monkeypatch.setattr(curator_status, "revisions_for", revisions_for)


def _link(n: int, key: str, path: str, symbol: str = "") -> dict[str, Any]:
    return {"memory_id": _id(n), "memory_key": key, "path": path, "qualified_name": symbol}


async def _status(**body: Any) -> CuratorStatusOutput:
    return await curator_status.handle_curator_status(
        CuratorStatusInput(org=ORG, namespace=NS, **body)
    )


# ---------------------------------------------------------------- the sections asked for


async def test_an_unknown_section_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError) as refused:
        CuratorStatusInput(org=ORG, namespace=NS, sections=["proposal"])  # type: ignore[list-item]
    assert refused.value.errors()[0]["loc"] == ("sections", 0)
    _store(monkeypatch)
    everything = await _status()
    assert None not in (everything.proposals, everything.flagged, everything.stale)
    only = await _status(sections=["stale"])
    assert (only.proposals, only.flagged) == (None, None)
    assert only.stale is not None and only.stale.unavailable == ""


async def test_a_section_not_asked_for_makes_no_read(monkeypatch: pytest.MonkeyPatch) -> None:
    _store(monkeypatch)

    async def unread(*_: Any, **__: Any) -> Any:
        raise AssertionError("a section that was not asked for was read")

    for name in ("harmed", "failed_keys", "rows_tagged"):
        monkeypatch.setattr(store, name, unread)
    monkeypatch.setattr(curator_status, "stale_links", unread)
    out = await _status(sections=["proposals"])
    assert out.proposals is not None and (out.flagged, out.stale) == (None, None)


async def test_an_empty_namespace_answers_zeros_and_empty_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _store(monkeypatch)
    out = await _status()
    assert out.model_dump() == {
        "proposals": {
            "pending": 0,
            "oldest_days": 0,
            "filed_7d": 0,
            "decided_7d": 0,
            "over_scan_cap": False,
            "unavailable": "",
        },
        "flagged": {"items": [], "unavailable": ""},
        "stale": {"items": [], "unavailable": ""},
    }


# ---------------------------------------------------------------- the scan cap


@pytest.mark.parametrize(
    "over",
    [
        {"harmed": [(1, 3), (2, 2), (3, 1)]},
        {"failed": [("a", 2), ("b", 1), ("c", 1)]},
    ],
    ids=["harm reports", "failed keys"],
)
async def test_a_section_at_its_scan_cap_says_too_large_and_the_rest_answers(
    monkeypatch: pytest.MonkeyPatch, over: dict[str, Any]
) -> None:
    monkeypatch.setattr(store, "SCAN_CAP", 2)
    live = [_row(1, "a"), _row(2, "b"), _row(3, "c"), _row(4, "d", "conflicted")]
    _store(
        monkeypatch,
        queue=(3, 9),
        filed=2,
        rows=live,
        tagged=[live[3]],
        links=[_link(1, "a", "src/app.py")],
        **over,
    )
    out = await _status()
    assert out.flagged is not None and out.stale is not None and out.proposals is not None
    # A cut list is never served as the whole one.
    assert (out.flagged.unavailable, out.flagged.items) == ("too_large", [])
    assert (out.proposals.pending, out.proposals.oldest_days, out.proposals.filed_7d) == (3, 9, 2)
    assert out.stale.unavailable == ""
    assert [(i.code, i.memory_key) for i in out.stale.items] == [
        ("stale_link", "a"),
        ("source_changed", "d"),
    ]


async def test_a_section_under_its_scan_cap_lists_every_finding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store, "SCAN_CAP", 2)
    _store(
        monkeypatch,
        harmed=[(1, 3), (2, 2)],
        failed=[("b", 2), ("a", 1)],
        rows=[_row(1, "a"), _row(2, "b")],
    )
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None and flagged.unavailable == ""
    assert [(i.code, i.memory_key, i.count) for i in flagged.items] == [
        ("harm_reported", "a", 3),
        ("harm_reported", "b", 2),
        ("graded_fails", "b", 2),
        ("graded_fails", "a", 1),
    ]


async def test_a_failed_key_more_identities_hold_than_the_scan_cap_says_too_large(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run names a key, and each agent, user and session that wrote the key holds a
    fact under it: one key can stand for more facts than the section reads."""
    monkeypatch.setattr(store, "SCAN_CAP", 2)
    holders = [_row(3, "a"), _row(1, "a"), _row(2, "a")]
    _store(monkeypatch, failed=[("a", 1)], rows=holders)
    over = (await _status(sections=["flagged"])).flagged
    assert over is not None and (over.unavailable, over.items) == ("too_large", [])
    _store(monkeypatch, failed=[("a", 1)], rows=holders[:2])
    at = (await _status(sections=["flagged"])).flagged
    assert at is not None and at.unavailable == ""
    # Every holder is listed, in one order on every call.
    assert [(i.memory_id, i.memory_key, i.count) for i in at.items] == [
        (_id(1), "a", 1),
        (_id(3), "a", 1),
    ]


async def test_pending_over_the_listing_cap_is_said_and_still_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(curator_status.settings, "memory_proposals_scan_cap", 5)
    _store(monkeypatch, queue=(5, 1))
    at = (await _status(sections=["proposals"])).proposals
    _store(monkeypatch, queue=(6, 1))
    over = (await _status(sections=["proposals"])).proposals
    assert at is not None and over is not None
    assert (at.pending, at.over_scan_cap) == (5, False)
    assert (over.pending, over.over_scan_cap, over.unavailable) == (6, True, "")


# ---------------------------------------------------------------- the findings


async def test_only_accepted_facts_are_flagged_and_limit_cuts_each_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = [
        _row(1, "a"),
        _row(2, "b", "conflicted"),
        _row(3, "c", "proposed"),
        _row(4, "d"),
        _row(5, "e"),
        _row(6, "f", "deleted"),
    ]
    _store(
        monkeypatch,
        # Row 6 was deleted since its report, and the namespace does not hold row 9.
        harmed=[(6, 9), (9, 8), (2, 7), (3, 6), (1, 5), (4, 4)],
        failed=[("e", 2), ("b", 1), ("c", 1)],
        rows=live,
        tagged=[live[0], live[1], live[3]],
        links=[_link(5, "e", "src/app.py", "App.run")],
    )
    out = await _status()
    assert out.flagged is not None and out.stale is not None
    assert [(i.code, i.memory_key, i.count) for i in out.flagged.items] == [
        ("harm_reported", "a", 5),
        ("harm_reported", "d", 4),
        ("graded_fails", "e", 2),
    ]
    # A conflicted fact with a stale source is still stale: its conflict is another list.
    assert [(i.code, i.memory_key, i.ref) for i in out.stale.items] == [
        ("stale_link", "e", "src/app.py::App.run"),
        ("source_changed", "a", ""),
        ("source_changed", "b", ""),
        ("source_changed", "d", ""),
    ]
    cut = await _status(limit=2)
    assert cut.flagged is not None and cut.stale is not None
    assert [i.memory_key for i in cut.flagged.items] == ["a", "d"]
    assert [i.memory_key for i in cut.stale.items] == ["e", "a"]


async def _one_finding_per_code(monkeypatch: pytest.MonkeyPatch) -> list[CuratorFinding]:
    """The report's findings for a namespace that holds one fact for each code, in the
    order the report lists them: rows 1, 2, 4 and 3."""
    live = [_row(1, "a"), _row(2, "b"), _row(3, "c"), _row(4, "d")]
    _store(
        monkeypatch,
        harmed=[(1, 1)],
        failed=[("b", 1)],
        rows=live,
        tagged=[live[2]],
        links=[_link(4, "d", "src/app.py")],
    )
    out = await _status()
    assert out.flagged is not None and out.stale is not None
    return [*out.flagged.items, *out.stale.items]


async def test_every_apply_names_a_registered_op_with_its_declared_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = await _one_finding_per_code(monkeypatch)
    assert sorted(i.code for i in items) == sorted(codes.FINDING_TITLES)
    for n, item in zip((1, 2, 4, 3), items, strict=True):
        assert item.apply is not None
        op = OPERATIONS_BY_NAME[item.apply.op]
        assert item.apply.required_role == op.required_role.name.lower() == "writer"
        assert (item.apply.op, item.apply.via) == ("memory.update_by_id", "op")
        # The person supplies the new value; every other argument is the op's own field.
        assert item.apply.args_complete is False
        assert item.apply.args == {"org": ORG, "memory_id": _id(n), "if_match_sha256": _sha(n)}
        assert set(item.apply.args) <= set(op.input_model.model_fields)
        assert "value" in op.input_model.model_fields
        assert "if_match_sha256" in item.apply.guard


async def test_a_fact_whose_hash_is_not_cited_is_listed_without_a_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A report cites no hash for a high-sensitivity fact or a value over its hash bound.
    An empty `if_match_sha256` is no precondition: the write it names would overwrite a
    change made since the report."""
    _store(monkeypatch, harmed=[(1, 2)], rows=[_row(1, "a", sha="")])
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None
    (item,) = flagged.items
    assert (item.memory_key, item.count, item.apply) == ("a", 2, None)


async def test_a_fact_that_is_no_longer_live_when_its_revision_is_read_is_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = [_row(1, "a"), _row(2, "b")]
    _store(monkeypatch, harmed=[(1, 3), (2, 2)], rows=live, tagged=live)

    async def one_left(*_: Any, **__: Any) -> dict[str, dict[str, Any]]:
        # Row 1 was deleted, or rewritten on the memory authority, after the sections read it.
        return {_id(2): {"memory_id": _id(2), "memory_key": "b", "content_sha256": _sha(2)}}

    monkeypatch.setattr(curator_status, "revisions_for", one_left)
    out = await _status()
    assert out.flagged is not None and out.stale is not None
    assert [(i.memory_key, i.count) for i in out.flagged.items] == [("b", 2)]
    assert [i.memory_key for i in out.stale.items] == ["b"]
    # The revisions of `limit` facts are read, so the list is short by the one that left.
    cut = await _status(sections=["flagged"], limit=1)
    assert cut.flagged is not None and cut.flagged.items == []


async def test_one_read_cites_every_fact_the_lists_show(monkeypatch: pytest.MonkeyPatch) -> None:
    live = [_row(1, "a"), _row(2, "b"), _row(3, "c")]
    _store(monkeypatch, harmed=[(1, 1)], rows=live, tagged=live[:2])
    cited = curator_status.revisions_for
    asked: list[list[str]] = []

    async def counted(
        org: str, ns: str, samples: list[dict[str, Any]], *, scope: Any
    ) -> dict[str, dict[str, Any]]:
        asked.append([s["memory_id"] for s in samples])
        return await cited(org, ns, samples, scope=scope)

    monkeypatch.setattr(curator_status, "revisions_for", counted)
    out = await _status()
    assert out.flagged is not None and out.stale is not None
    assert [i.memory_key for i in out.flagged.items] == ["a"]
    assert [i.memory_key for i in out.stale.items] == ["a", "b"]
    # Row 1 is on both lists and is asked for once; row 3 is on neither.
    assert asked == [[_id(1), _id(2)]]
    # A report of counts names no fact, and that read sends no statement for none.
    await _status(sections=["proposals"])
    assert asked[1:] == [[]]


async def test_every_code_has_a_title(monkeypatch: pytest.MonkeyPatch) -> None:
    """The codes the report lists facts under are the keys of the domain table, and each
    finding carries its code's words, which every surface prints."""
    items = await _one_finding_per_code(monkeypatch)
    assert {i.code for i in items} == set(codes.FINDING_TITLES)
    assert all(i.title.strip() for i in items)
    assert [i.title for i in items] == [codes.FINDING_TITLES[i.code] for i in items]


def test_the_op_is_for_a_namespace_admin_and_is_refused_to_a_narrowed_token() -> None:
    from server.identity.domain.read_scope import honours_read_scope
    from server.operations.base import Role

    op = OPERATIONS_BY_NAME["curator.status"]
    assert (op.required_role, op.idempotent, op.audit, op.writes) == (
        Role.ADMIN,
        True,
        False,
        False,
    )
    assert (op.maturity, op.row_scoped, op.skip_namespace_authz) == ("experimental", False, False)
    assert not honours_read_scope("curator.status")


# ---------------------------------------------------------------- the statements


VALUE = "the text of a fact, which no answer holds"


def _fact(n: int, key: str, status: str = "active", **kw: Any) -> str:
    """One version of a memory row; `age_days` is the age of the fact, not of the version.
    Its stored hash column is not the hash of its value, as for an object that holds a
    null field."""
    cols = {
        "org": f"'{ORG}'",
        "namespace": f"'{kw.get('ns', NS)}'",
        "agent": f"'{kw.get('agent', 'writer')}'",
        "memory_key": f"'{key}'",
        "memory_type": "'semantic'",
        "value": f"'{VALUE}'",
        "sensitivity": f"'{kw.get('sensitivity', '')}'",
        "version": str(kw.get("version", 1)),
        "created_at": f"now() - toIntervalDay({kw.get('age_days', 0)})",
        "status": f"'{status}'",
        "memory_id": f"'{_id(n)}'",
        "tags": "[" + ", ".join(f"'{t}'" for t in kw.get("tags", ())) + "]",
        "content_sha256": f"'{_sha(n)}'",
        "tombstoned_at": "now()" if kw.get("deleted") else "NULL",
    }
    return f"INSERT INTO loom.memory ({', '.join(cols)}) VALUES ({', '.join(cols.values())})"


def _decision(event: str, age_days: int, ns: str = NS) -> str:
    return (
        "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject, request_id) "
        f"VALUES (now64(3) - toIntervalDay({age_days}), '{event}', '{ORG}', '{ns}', "
        "'human:reviewer', '{}', 'r')"
    )


def _usage(n: int, harm: int, ns: str = NS, used: int = 0) -> str:
    return (
        "INSERT INTO loom.memory_usage_totals (memory_id, org, namespace, evidence_count, "
        "recall_count, used_count, harm_count, last_recalled_at, bumped_at) "
        f"VALUES ('{_id(n)}', '{ORG}', '{ns}', 0, 0, {used}, {harm}, now(), now())"
    )


def _run(run_id: str, grade: str, keys: list[str], *, ns: str = NS, version: int = 1) -> str:
    used = "[" + ", ".join(f"'{k}'" for k in keys) + "]"
    return (
        "INSERT INTO loom.agent_runs (org, namespace, agent, run_id, goal, status, "
        f"memories_used, grade, version) VALUES ('{ORG}', '{ns}', 'a', '{run_id}', 'g', "
        f"'completed', {used}, '{grade}', {version})"
    )


MEMORY = (ddl("memory"), ddl("memory_versions"), view("memory_versions_mv"))


@needs_clickhouse
async def test_the_queue_counts_pending_filed_and_decided_from_the_rows() -> None:
    ch = LocalCH(
        *MEMORY,
        ddl("audit_log"),
        _fact(1, "waiting", "proposed", age_days=12),
        _fact(2, "fresh", "proposed", age_days=2),
        # Filed three days ago and rejected since: no longer pending, still filed.
        _fact(3, "refused", "proposed", age_days=3),
        _fact(3, "refused", "rejected", age_days=3, version=2),
        # Filed before the window and accepted inside it: decided, not filed.
        _fact(4, "taken", "proposed", age_days=20),
        _fact(4, "taken", "active", age_days=20, version=2),
        # Never a proposal: a fact, and a fact a writer rejected.
        _fact(5, "plain", age_days=1),
        _fact(6, "dropped", "rejected", age_days=1),
        # A proposal its writer deleted, and one of another namespace.
        _fact(7, "withdrawn", "proposed", age_days=30),
        _fact(7, "withdrawn", "proposed", age_days=30, version=2, deleted=True),
        _fact(8, "elsewhere", "proposed", ns="other"),
        _decision("memory.proposal_reject", 1),
        _decision("memory.proposal_accept", 2),
        _decision("memory.proposal_accept", 10),
        _decision("memory.proposal_accept", 1, ns="other"),
        _decision("memory.set", 1),
    )
    assert await store.proposal_queue(ORG, NS, ch=ch) == {"pending": 2, "oldest_days": 12}
    assert await store.proposals_filed(ORG, NS, ch=ch) == 2
    assert await store.proposals_decided(ORG, NS, ch=ch) == 2
    assert await store.proposal_queue(ORG, "empty", ch=ch) == {"pending": 0, "oldest_days": 0}
    assert await store.proposals_filed(ORG, "empty", ch=ch) == 0
    assert await store.proposals_decided(ORG, "empty", ch=ch) == 0


@needs_clickhouse
async def test_harm_reports_are_read_most_first_and_a_retracted_one_is_not_read() -> None:
    ch = LocalCH(
        ddl("memory_usage_totals"),
        _usage(1, 1),
        _usage(1, 2),
        _usage(2, 5),
        # Reported and retracted: nothing is left to look at.
        _usage(3, 1),
        _usage(3, -1),
        _usage(4, 0, used=6),
        _usage(5, 9, ns="other"),
    )
    assert await store.harmed(ORG, NS, limit=10, ch=ch) == [
        {"id": _id(2), "harm": 5},
        {"id": _id(1), "harm": 3},
    ]
    assert await store.harmed(ORG, NS, limit=1, ch=ch) == [{"id": _id(2), "harm": 5}]


@needs_clickhouse
async def test_failed_keys_count_the_runs_whose_grade_is_fail_now() -> None:
    ch = LocalCH(
        ddl("agent_runs"),
        # A key a run names twice is relied on by one run.
        _run("r1", "fail", ["k1", "k2", "k1"]),
        _run("r2", "pass", ["k1"]),
        _run("r3", "fail", []),
        # Regraded: the run's last verdict is a pass.
        _run("r4", "fail", ["k1"]),
        _run("r4", "pass", ["k1"], version=2),
        _run("r5", "", ["k3"]),
        _run("r6", "fail", ["k9"], ns="other"),
        _run("r7", "fail", ["k2", ""]),
    )
    assert await store.failed_keys(ORG, NS, limit=10, ch=ch) == [
        {"memory_key": "k2", "fails": 2},
        {"memory_key": "k1", "fails": 1},
    ]
    assert await store.failed_keys(ORG, NS, limit=1, ch=ch) == [{"memory_key": "k2", "fails": 2}]


@needs_clickhouse
async def test_rows_are_read_by_key_and_tag_inside_the_namespace_and_the_statuses() -> None:
    ch = LocalCH(
        ddl("memory"),
        _fact(1, "a", tags=["source-changed"]),
        _fact(2, "a", agent="other-writer"),
        _fact(3, "b", "conflicted", tags=["source-changed", "x"], version=5),
        _fact(4, "c", "proposed", tags=["source-changed"]),
        _fact(5, "d", tags=["source-changed"]),
        _fact(5, "d", tags=["source-changed"], version=2, deleted=True),
        # The same id and key in another namespace (a restored namespace keeps its ids).
        _fact(1, "a", ns="other", tags=["source-changed"]),
        _fact(6, "e"),
    )
    accepted, served = ("active",), ("active", "conflicted")

    def keys(rows: list[dict[str, Any]]) -> list[tuple[str, str]]:
        return sorted((r["id"], r["memory_key"]) for r in rows)

    # Every identity holding the key is one row.
    wanted = ["a", "b", "c", "d"]
    by_key = await store.rows_by_key(ORG, NS, wanted, statuses=accepted, limit=10, ch=ch)
    assert keys(by_key) == [(_id(1), "a"), (_id(2), "a")]
    # A row is its id and key: the hash a finding cites is read with its live revision.
    assert all(set(r) == {"id", "memory_key"} for r in by_key)
    assert keys(await store.rows_by_key(ORG, NS, wanted, statuses=served, limit=10, ch=ch)) == [
        (_id(1), "a"),
        (_id(2), "a"),
        (_id(3), "b"),
    ]
    assert len(await store.rows_by_key(ORG, NS, wanted, statuses=accepted, limit=1, ch=ch)) == 1
    assert await store.rows_by_key(ORG, NS, [], statuses=accepted, limit=10, ch=ch) == []
    tagged = await store.rows_tagged(ORG, NS, "source-changed", statuses=served, limit=10, ch=ch)
    assert [(r["id"], r["memory_key"]) for r in tagged] == [(_id(3), "b"), (_id(1), "a")]
    newest = await store.rows_tagged(ORG, NS, "source-changed", statuses=served, limit=1, ch=ch)
    assert [r["memory_key"] for r in newest] == ["b"]


@needs_clickhouse
async def test_the_report_runs_its_statements_and_cites_the_hash_a_read_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The handler over the real statements: a harmed fact and a fact a failed run relied
    on are flagged, a conflicted one is not, each write is guarded by the hash `memory.get`
    serves and not by the stored column, a high-sensitivity fact is listed without a
    write, and the answer holds no text of any value."""
    ch = LocalCH(
        *MEMORY,
        ddl("audit_log"),
        ddl("memory_usage_totals"),
        ddl("agent_runs"),
        _fact(1, "harmed"),
        _fact(2, "disputed", "conflicted"),
        _fact(3, "failed"),
        _fact(4, "moved", tags=["source-changed"]),
        _fact(5, "trial", "proposed", age_days=4),
        _fact(6, "secret", sensitivity="high"),
        _usage(1, 2),
        _usage(2, 4),
        _usage(6, 1),
        _run("r1", "fail", ["failed", "disputed", "trial"]),
        _decision("memory.proposal_reject", 1),
    )
    monkeypatch.setattr(store, "_default_client", lambda: ch)

    async def stale_links(org: str, ns: str, *, limit: int) -> list[dict[str, Any]]:
        return [_link(3, "failed", "src/app.py", "run")]

    async def statuses_by_ids(
        org: str, ns: str, ids: list[str], *, scope: Any
    ) -> list[dict[str, Any]]:
        return await reads.statuses_by_ids(org, ns, ids, scope=scope, ch=ch)

    async def revisions_for(
        org: str, ns: str, samples: list[dict[str, Any]], *, scope: Any
    ) -> dict[Any, dict[str, Any]]:
        return await finding_evidence.revisions_for(org, ns, samples, scope=scope, ch=ch)

    monkeypatch.setattr(curator_status, "statuses_by_ids", statuses_by_ids)
    monkeypatch.setattr(curator_status, "stale_links", stale_links)
    monkeypatch.setattr(curator_status, "revisions_for", revisions_for)
    out = await _status()
    assert out.proposals is not None and out.flagged is not None and out.stale is not None
    assert out.proposals.model_dump() == {
        "pending": 1,
        "oldest_days": 4,
        "filed_7d": 1,
        "decided_7d": 1,
        "over_scan_cap": False,
        "unavailable": "",
    }
    assert [(i.code, i.memory_id, i.memory_key, i.count) for i in out.flagged.items] == [
        ("harm_reported", _id(1), "harmed", 2),
        ("harm_reported", _id(6), "secret", 1),
        ("graded_fails", _id(3), "failed", 1),
    ]
    assert [(i.code, i.memory_id, i.ref) for i in out.stale.items] == [
        ("stale_link", _id(3), "src/app.py::run"),
        ("source_changed", _id(4), ""),
    ]
    served = served_content_sha256(VALUE)
    assert served not in {_sha(n) for n in range(1, 7)}
    for item in (*out.flagged.items, *out.stale.items):
        assert item.title == codes.FINDING_TITLES[item.code]
        if item.memory_key == "secret":
            assert item.apply is None
            continue
        assert item.apply is not None
        assert item.apply.args == {
            "org": ORG,
            "memory_id": item.memory_id,
            "if_match_sha256": served,
        }
    assert VALUE not in out.model_dump_json()
