"""The grace deadline's stamp pass (`collection_wide_ack.stamp_due`): it stamps each
collection-wide source due an acknowledgement or a declaration with no deadline, once, in
the orgs the registry admits, through the source-options write; a cut pass goes on where
it stopped; and the retirement pass runs it only once every live process keeps
acknowledgements, from the place its stored cursor keeps."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.code.app.index.pass_budget import PassBudget
from server.core.datetimes import utc_now
from server.core.errors import OverloadedError
from server.knowledge.app import catalog_admin, mail_guard, source_retirements
from server.knowledge.app import collection_wide_ack as cwa
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import exposure
from server.knowledge.domain.assigned_source import ASSIGNMENT, MAX_STORED_CONFIG_BYTES
from server.knowledge.domain.mail_guard import SHAPE
from server.knowledge.domain.sources import KnowledgeSource, WorkerSourceHistory
from server.settings import settings
from tests.unit import clickhouse_local

ACKED = {"at": "2026-01-01T00:00:00+00:00", "reader_count": 3}
Place = tuple[str, str, str]
START = cwa.store.PAGE_START


def _native(name: str, org: str = "acme", kind: str = "gdrive", **fields: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org=org,
        namespace="docs",
        name=name,
        kind=kind,
        source_id=f"id-{org}-{name}",
        config={},
        **{"items": [{"type": "folder", "id": "f1"}], "credential_mode": "shared", **fields},
    )


def _assigned(name: str, **fields: Any) -> KnowledgeSource:
    history = WorkerSourceHistory("", "mcp", "{}", "[]", "{}")
    return _native(
        name,
        kind="mcp",
        credential_mode="worker",
        worker_subject="sa:acme:reader",
        worker_history=history,
        **fields,
    )


class _Registry:
    """The source registry the pass reads and writes: rows by (org, namespace, name), the
    pages it read, each row it wrote, the `mail` column the cards of the sources named in
    `mail` hold, and the `acl_columns: ignore` those named in `acl` hold."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rows: list[KnowledgeSource]) -> None:
        self.rows = {(r.org, r.namespace, r.name): r for r in rows}
        self.pages: list[tuple[bool, tuple[str, str, str]]] = []
        self.written: list[KnowledgeSource] = []
        self.mail: set[str] = set()
        self.acl: set[str] = set()
        self.mail_column = json.dumps({"shape": SHAPE, "mailboxes": ["m"]})
        self.refused: list[str] | None = []
        monkeypatch.setattr(cwa.store, "collection_wide_page", self._page)
        monkeypatch.setattr(cwa.catalog_store, "read_ack_fields", self._read_ack_fields)
        monkeypatch.setattr(cwa, "_held_now", self._held_now)
        monkeypatch.setattr(cwa, "_write", self._write)
        monkeypatch.setattr(catalog_admin, "stored_card", self._stored_card)
        monkeypatch.setattr(cwa.org_registry, "work_refused", self._work_refused)
        monkeypatch.setattr(cwa.org_registry, "takes_work", lambda org, refused: org not in refused)
        monkeypatch.setattr(cwa.leases, "cluster_lease", _held)
        monkeypatch.setattr(source_ops, "sources_lease", _held)
        monkeypatch.setattr(cwa, "set_worker_identity", lambda *_a, **_k: None)
        monkeypatch.setattr(cwa, "STAMP_PAGE", 2)
        monkeypatch.setattr(settings, "knowledge_collection_wide_ack_grace_days", 14)
        monkeypatch.setattr(settings, "knowledge_collection_wide_ack_alert_days", 3)

    async def _page(
        self, *, stamped: bool, after: tuple[str, str, str], limit: int, ch: Any = None
    ) -> list[KnowledgeSource]:
        self.pages.append((stamped, after))
        found = sorted(
            (key, row)
            for key, row in self.rows.items()
            if bool(row.ack_due_at) is stamped and key > after
        )
        return [row for _, row in found[:limit]]

    async def _read_ack_fields(
        self, org: str, namespace: str, keys: list[tuple[str, str]]
    ) -> dict[tuple[str, str], dict[str, str]]:
        return {
            (n, s): {
                "mail": self.mail_column if n in self.mail else "",
                "acl_columns": "ignore" if n in self.acl else "",
            }
            for n, s in keys
            if n in self.mail | self.acl
        }

    async def _held_now(self, src: KnowledgeSource) -> KnowledgeSource | None:
        return self.rows.get((src.org, src.namespace, src.name))

    async def _write(self, row: KnowledgeSource) -> None:
        self.written.append(row)
        self.rows[(row.org, row.namespace, row.name)] = row

    async def _stored_card(self, src: KnowledgeSource) -> dict[str, str]:
        return {
            "mail": self.mail_column if src.name in self.mail else "",
            "acl_columns": "ignore" if src.name in self.acl else "",
        }

    async def _work_refused(self) -> list[str] | None:
        return self.refused


@contextlib.asynccontextmanager
async def _held(*_a: Any, **_k: Any) -> AsyncIterator[None]:
    yield


def _pass(budget: PassBudget | None = None, after: Place = START) -> cwa.StampPass:
    now = time.monotonic()
    spent = budget or PassBudget(now, now + 60.0)
    return asyncio.run(cwa.stamp_due(spent, after=after, worker="w", actor="system"))


@pytest.fixture
def names_mail(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(exposure, "names_mail", lambda raw: bool(raw))
    yield


def test_a_due_source_gets_the_grace_deadline_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a source due an acknowledgement with no deadline is not stamped now plus
    the grace days, when a source that takes none, or one acknowledged, is stamped, or
    when a second pass changes anything."""
    registry = _Registry(
        monkeypatch,
        [
            _native("wiki"),
            _native("chat", kind="slack"),
            _native("done", collection_wide_ack=ACKED),
        ],
    )
    before = utc_now()
    result = _pass()
    assert (result.stamped, result.failed, result.cut) == (1, 0, False)
    [row] = registry.written
    assert row.name == "wiki"
    at = exposure.due_at(row.ack_due_at)
    assert at is not None and before + timedelta(days=14) <= at <= utc_now() + timedelta(days=14)
    assert cwa.state(row) == "ack_due" and not cwa.withheld(row)
    again = _pass()
    assert again.stamped == 0 and len(registry.written) == 1


def test_a_suspended_orgs_source_gets_no_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a source of an org the registry refuses is stamped, its grace running
    while it serves nothing, or when an active org's source is left unstamped."""
    registry = _Registry(monkeypatch, [_native("wiki", org="acme"), _native("wiki", org="held")])
    registry.refused = ["held"]
    assert _pass().stamped == 1
    assert [(r.org, r.name) for r in registry.written] == [("acme", "wiki")]
    registry.refused = []
    assert _pass().stamped == 1
    assert [r.org for r in registry.written] == ["acme", "held"]


def test_an_unread_registry_stamps_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a pass stamps while `work_refused` answers None, the cell gate shut, or
    reads the registry at all."""
    registry = _Registry(monkeypatch, [_native("wiki")])
    registry.refused = None
    assert _pass() == cwa.StampPass()
    assert registry.written == [] and registry.pages == []


def test_an_acknowledgement_that_no_longer_covers_the_path_is_stamped(
    monkeypatch: pytest.MonkeyPatch, names_mail: None
) -> None:
    """Fails when a worker source that holds an acknowledgement but no declaration, or one
    due only for what its card says (the mail it names, or the ignored access columns its
    worker last reported, which a paused worker reports no more), is left with no
    deadline, or when one declaring `none` with neither is stamped."""
    registry = _Registry(
        monkeypatch,
        [
            _assigned("acked", collection_wide_ack=ACKED),
            _assigned("ignoring", upstream_rights={"value": "none"}),
            _assigned("mailed", upstream_rights={"value": "none"}),
            _assigned("open", upstream_rights={"value": "none"}),
        ],
    )
    registry.mail, registry.acl = {"mailed"}, {"ignoring"}
    assert _pass().stamped == 3
    carded = registry.mail | registry.acl
    stamped = {r.name: cwa.state(r, by_card=r.name in carded) for r in registry.written}
    assert stamped == {"acked": "declaration_due", "ignoring": "ack_due", "mailed": "ack_due"}
    assert all(r.ack_due_at for r in registry.written)


def _mapped(name: str, config_json: str | None = None) -> KnowledgeSource:
    """A source assigned to a worker reading its upstream through a mapped spec, as its
    stored row holds it (`config_json` in place of its assignment when given)."""
    config = {
        "version": 1,
        "reader": "mcp_mapped",
        "ref": "acme-wiki",
        "generation": 1,
        "profile_digest": "a" * 64,
        "selection": "selected",
        "changed_since": False,
        "max_documents": 10,
        "paused": False,
    }
    raw = json.dumps({ASSIGNMENT: json.dumps(config)}) if config_json is None else config_json
    return replace(
        _assigned(name),
        source_id=str(uuid.uuid5(uuid.NAMESPACE_URL, name)),
        worker_history=WorkerSourceHistory("", "mcp", raw, '[{"id": "page-1"}]', "{}"),
    )


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_mapped_spec_that_declared_none_is_stamped_from_the_row_its_page_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the stamp pass's page (`collection_wide_page`) reads an assigned source
    without its config, so a source running a mapped spec that declared `none` (which a
    mapped spec no longer takes) reads as needing nothing and never gets a deadline, or
    when it reads a config longer than any stored assignment holds."""
    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("knowledge_sources"))
    declared = exposure.with_ack(_mapped("wiki"), rights={"value": "none", "at": ACKED["at"]})
    huge = _mapped("huge", "x" * (MAX_STORED_CONFIG_BYTES + 1))
    stored = []
    for src in (declared, huge):
        assert src.worker_history is not None
        stored.append(cwa.store._row(src, cwa.store._history_columns(src, src.worker_history)))
    asyncio.run(ch.insert(cwa.store.TABLE, stored))
    read = asyncio.run(cwa.store.collection_wide_page(stamped=False, after=START, limit=5, ch=ch))
    assert [src.name for src in read] == ["huge", "wiki"]
    big, wiki = read
    assert big.worker_history is not None and big.worker_history.config_json == ""
    assert wiki.worker_history is not None and declared.worker_history is not None
    assert wiki.worker_history.config_json == declared.worker_history.config_json
    assert wiki.upstream_rights.get("value") == "none"
    registry = _Registry(monkeypatch, [wiki])
    assert _pass().stamped == 1
    [stamped] = registry.written
    assert stamped.ack_due_at and cwa.state(stamped) == "ack_due"


def test_a_mail_column_a_later_build_wrote_is_stamped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a worker source due only for the mail its card names is counted failed,
    never stamped, because a later build wrote the card's `mail` column: the stamp pass
    decides mail as its card read does (`exposure.names_mail`), not through the parser
    that refuses such a column 503 `rollout_incomplete`."""
    registry = _Registry(monkeypatch, [_assigned("mailed", upstream_rights={"value": "none"})])
    registry.mail = {"mailed"}
    registry.mail_column = json.dumps({"shape": f"{SHAPE}_v2", "mailboxes": ["m"]})
    with pytest.raises(OverloadedError):
        mail_guard.stored_config(registry.mail_column)
    result = _pass()
    assert (result.stamped, result.failed) == (1, 0)
    [row] = registry.written
    assert row.ack_due_at and cwa.state(row, by_card=True) == "ack_due"


def test_an_assignment_that_outgrew_its_acknowledgement_before_the_mark_is_stamped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an assignment that adds a root to an acknowledged worker source before
    every live process keeps acknowledgements stores it holding the acknowledgement it
    outgrew, which reads `ok`, so no stamp pass after the mark gives it a deadline and it
    serves past the grace period."""
    from types import SimpleNamespace

    from server.knowledge.app import assigned_sources

    monkeypatch.setattr(cwa.document_rules, "person_over_http", lambda **_: False)
    rights = {"value": "per_item", "at": "2026-01-01T00:00:00+00:00"}
    held = _assigned("wiki", collection_wide_ack=ACKED, upstream_rights=rights)
    assert held.worker_history is not None
    wider = replace(held, worker_history=replace(held.worker_history, items_json='[{"id": "p2"}]'))
    plan = assigned_sources._Plan("wiki", wider, created=False, changed=True, held=held)
    sent: Any = SimpleNamespace(upstream_rights=None, collection_wide_ack=None)
    after, _ = asyncio.run(
        assigned_sources._acknowledged(plan, sent, card=cwa.CardSays(), held_card=cwa.CardSays())
    )
    assert cwa.state(after.row) == "ack_due" and not after.row.ack_due_at
    registry = _Registry(monkeypatch, [after.row])
    assert _pass().stamped == 1
    [row] = registry.written
    assert cwa.state(row) == "ack_due" and exposure.due_at(row.ack_due_at) is not None


def test_a_source_acknowledged_since_the_page_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the stamp writes over a source a person acknowledged between the page
    read and the lease: the row read again under the lease decides."""
    registry = _Registry(monkeypatch, [_native("wiki")])
    page = registry._page

    async def acknowledged_after(**kw: Any) -> list[KnowledgeSource]:
        rows = await page(**kw)
        for row in rows:
            key = (row.org, row.namespace, row.name)
            registry.rows[key] = replace(row, collection_wide_ack=ACKED)
        return rows

    monkeypatch.setattr(cwa.store, "collection_wide_page", acknowledged_after)
    assert _pass().stamped == 0 and registry.written == []


@dataclass
class _Spent(PassBudget):
    """A budget spent after it is checked twice."""

    checks: int = 0

    def exhausted(self) -> bool:
        self.checks += 1
        return self.checks > 2


def test_a_cut_pass_goes_on_where_it_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a pass the budget cuts answers the registry's start, so sources past
    what one pass reads are never stamped, when it is not reported cut, or when a pass
    that reads to the end does not answer the start for the next one."""
    registry = _Registry(
        monkeypatch, [_native("a0"), *(_native(f"s{n}", kind="slack") for n in range(4))]
    )
    registry.rows[("acme", "docs", "s9")] = _native("s9")
    first = _pass(_Spent(0.0, 1.0))
    assert first.cut and first.stamped == 1 and first.after == ("acme", "docs", "s2")
    read = len(registry.pages)
    second = _pass(after=first.after)
    assert registry.pages[read] == (False, first.after)
    assert second.stamped == 1 and not second.cut and second.after == START
    assert [r.name for r in registry.written] == ["a0", "s9"]


@dataclass
class _SlowReads(PassBudget):
    """A budget a page read spends whole: each read outlasts the stamps' share."""

    read: bool = False

    def exhausted(self) -> bool:
        return self.read


def test_a_pass_whose_page_read_outlasts_its_budget_still_moves_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a pass whose page read alone outlasts its budget ends where it started,
    so no source past that page is ever stamped: a source not due, and one of an org the
    registry refuses, moves the cursor past it, and every pass gets past one namespace
    before its budget can cut it."""

    def chat(namespace: str) -> KnowledgeSource:
        return replace(_native("chat", kind="slack"), namespace=namespace)

    registry = _Registry(
        monkeypatch,
        [
            *(chat(f"n{n}") for n in range(3)),
            replace(_native("wiki"), namespace="n9"),
            _native("wiki", org="held"),
        ],
    )
    registry.refused = ["held"]
    budget = _SlowReads(0.0, 1.0)
    page = registry._page

    async def slow(**kw: Any) -> list[KnowledgeSource]:
        budget.read = True
        return await page(**kw)

    monkeypatch.setattr(cwa.store, "collection_wide_page", slow)
    ends: list[tuple[bool, Place]] = []
    after = START
    for _ in range(5):
        budget.read = False
        result = _pass(budget, after=after)
        ends.append((result.cut, result.after))
        after = result.after
    assert ends == [
        (True, ("acme", "n0", "chat")),
        (True, ("acme", "n1", "chat")),
        (True, ("acme", "n2", "chat")),
        (True, ("acme", "n9", "wiki")),
        (False, START),
    ]
    assert [(r.org, r.namespace, r.name) for r in registry.written] == [("acme", "n9", "wiki")]


def test_a_failed_stamp_is_counted_and_the_others_go_on(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = _Registry(monkeypatch, [_native("a"), _native("b")])
    write = registry._write

    async def failing(row: KnowledgeSource) -> None:
        if row.name == "a":
            raise RuntimeError("store down")
        await write(row)

    monkeypatch.setattr(cwa, "_write", failing)
    result = _pass()
    assert (result.stamped, result.failed) == (1, 1)
    assert [r.name for r in registry.written] == ["b"]


def test_a_failed_page_read_stops_the_stamps_where_they_got_to_and_still_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page read that fails loses the place the stamps reached, is not
    reported cut and counted failed, or skips the count, so a read that fails every pass
    silences the alert."""
    registry = _Registry(
        monkeypatch,
        [
            *(_native(name) for name in ("a", "b", "c")),
            _native("past", ack_due_at=(utc_now() - timedelta(days=1)).isoformat()),
        ],
    )
    page = registry._page

    async def failing(**kw: Any) -> list[KnowledgeSource]:
        if not kw["stamped"] and kw["after"] != START:
            raise ConnectionError("store down")
        return await page(**kw)

    monkeypatch.setattr(cwa.store, "collection_wide_page", failing)
    result = _pass()
    assert result == cwa.StampPass(
        stamped=2, failed=1, cut=True, withheld=1, after=("acme", "docs", "b")
    )
    assert [r.name for r in registry.written] == ["a", "b"]


def test_a_failed_count_keeps_the_stamps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a count that fails drops what the stamps did, raises out of the pass, or
    is not counted failed, so a count failing on every pass would be silent."""
    registry = _Registry(monkeypatch, [_native("wiki")])
    page = registry._page

    async def failing(**kw: Any) -> list[KnowledgeSource]:
        if kw["stamped"]:
            raise ConnectionError("store down")
        return await page(**kw)

    monkeypatch.setattr(cwa.store, "collection_wide_page", failing)
    assert _pass() == cwa.StampPass(stamped=1, failed=1)
    assert [r.name for r in registry.written] == ["wiki"]


def test_a_namespace_whose_cards_cannot_be_read_is_left_for_the_next_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace whose cards cannot be read stops the pass, stamps a source
    whose due state its card decides, is not counted as one failure, or holds the cursor,
    so the namespaces after it are never stamped."""
    registry = _Registry(
        monkeypatch,
        [
            replace(_assigned("open", upstream_rights={"value": "none"}), namespace="a"),
            replace(_native("wiki"), namespace="a"),
            replace(_native("wiki"), namespace="b"),
        ],
    )
    read_cards = registry._read_ack_fields

    async def failing(org: str, namespace: str, keys: list[tuple[str, str]]) -> Any:
        if namespace == "a":
            raise ConnectionError("store down")
        return await read_cards(org, namespace, keys)

    monkeypatch.setattr(cwa.catalog_store, "read_ack_fields", failing)
    assert _pass() == cwa.StampPass(stamped=1, failed=1)
    assert [(r.namespace, r.name) for r in registry.written] == [("b", "wiki")]


def test_the_pass_counts_the_sources_due_soon_and_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a source past its deadline is not counted withheld, one within the alert
    days not counted due soon, or one further off, or of a refused org, counted, or when
    a pass whose stamps the budget cut counts nothing, so the alert's counter is added
    only on the pass that ends a round of the registry."""

    def at(days: float) -> str:
        return (utc_now() + timedelta(days=days)).isoformat()

    registry = _Registry(
        monkeypatch,
        [
            _native("past", ack_due_at=at(-1)),
            _native("near", ack_due_at=at(2)),
            _native("far", ack_due_at=at(10)),
            _native("held", org="paused", ack_due_at=at(-1)),
            *(replace(_native("chat", kind="slack"), namespace=f"n{n}") for n in range(2)),
        ],
    )
    registry.refused = ["paused"]
    result = _pass()
    assert (result.cut, result.withheld, result.due_soon) == (False, 1, 1)
    cut = _pass(_SlowReads(0.0, 1.0, read=True))
    assert (cut.cut, cut.withheld, cut.due_soon) == (True, 1, 1)


def test_the_retirement_pass_stamps_only_once_the_fleet_keeps_acknowledgements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the retirement pass stamps before every live process keeps
    acknowledgements, when it does not record the counts, when a cut stamp pass lets the
    pass be put off as idle, or when the stamps do not read on from the place the last
    pass left."""
    ran: list[tuple[float, Place]] = []
    fleet = [False]
    held, cut = ("acme", "docs", "a"), ("acme", "docs", "b")

    async def fleet_at(_ch: Any, migration: int) -> bool:
        assert migration == exposure.COLLECTION_WIDE_ACK_MIGRATION
        return fleet[0]

    async def stamp_due(
        budget: PassBudget, *, after: Place, worker: str, actor: str
    ) -> cwa.StampPass:
        ran.append((budget.seconds, after))
        return cwa.StampPass(stamped=1, cut=True, due_soon=2, withheld=3, after=cut)

    monkeypatch.setattr(source_retirements.machines, "fleet_at", fleet_at)
    monkeypatch.setattr(source_retirements, "get_client", lambda: object())
    monkeypatch.setattr(source_retirements.collection_wide_ack, "stamp_due", stamp_due)
    found = source_retirements.Expired()
    assert asyncio.run(source_retirements._stamp_due(found, held)) == (True, held)
    assert ran == [] and (found.ack_due_soon, found.ack_withheld) == (0, 0)
    fleet[0] = True
    assert asyncio.run(source_retirements._stamp_due(found, held)) == (False, cut)
    # A budget is the difference of two clock readings, so it is near the bound.
    assert ran == [(pytest.approx(source_retirements.STAMP_SECONDS), held)]
    assert (found.ack_due_soon, found.ack_withheld) == (2, 3)


def test_the_stamps_place_is_kept_in_the_workers_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the place a cut stamp pass reached is not stored beside the queue's and
    the scan's, so a restart or another replica's pass reads every source again, when a
    cursor that names no such place does not start the stamps over, or when one that
    names the scan's place alone loses it."""
    queue_at, scan_at, stamp_at = ("k", "F" * 64), ("A" * 64, "n", "s"), ("acme", "docs", "b")
    cursor = [source_retirements._cursor(queue_at, scan_at, stamp_at)]
    monkeypatch.setattr(source_retirements.pass_context, "resume_cursor", lambda: cursor[0])
    assert source_retirements._after() == (queue_at, scan_at, stamp_at)
    cursor[0] = source_retirements._cursor(queue_at, START, stamp_at)
    assert source_retirements._after() == (queue_at, START, stamp_at)
    for written in (json.dumps(list(queue_at)), json.dumps([*queue_at[:1], "F" * 64 + '["a"]'])):
        cursor[0] = written
        assert source_retirements._after() == (queue_at, START, START)
    cursor[0] = json.dumps([queue_at[0], queue_at[1] + json.dumps(list(scan_at))])
    assert source_retirements._after() == (queue_at, scan_at, START)
    assert source_retirements._cursor(("", ""), START, START) == json.dumps(["", ""])


def test_a_due_at_that_cannot_be_read_withholds() -> None:
    """Fails when a deadline that does not parse serves the source: it reads as past."""
    now = datetime.fromisoformat("2026-06-01T00:00:00+00:00")
    assert exposure.past_due("not a time", now)
    assert exposure.past_due("2026-05-31T23:59:59", now)
    assert not exposure.past_due("2026-06-02T00:00:00+00:00", now)
