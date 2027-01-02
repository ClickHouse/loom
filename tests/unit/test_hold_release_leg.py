"""The release leg (`hold_release`) and its worker (`knowledge_source_governance`): what a
released legal hold let go runs, through the evaluator registered for its cause, and only
over the sync worker's unchanged write; the pass cursor that walks changed namespaces in
rounds and the rest in rotation; when a pass is behind."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib
import itertools
import json
import logging
import random
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch, pg
from server.core.errors import LegalHoldError, OverloadedError
from server.erasure.store import org_deletions
from server.knowledge.app import (
    document_removals,
    hold_release,
    legal_holds,
    legal_holds_boot,
    removal_audit,
    slack_release,
)
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable, held_params
from server.knowledge.domain.removals import TRANSITIONS, Decided, Removal, listing_digest
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, source_tag
from server.knowledge.store import revocation_queue
from server.knowledge.store.pg_documents import HeadMoved
from server.knowledge.workers import source_governance
from server.workers import pass_context
from server.workers.registry import worker_spec
from server.workers.status import public_counts_of
from server.workers.supervisor import next_interval_seconds
from tests._inner_run import run_inner
from tests.unit.test_privacy_remove_heads import Unread, _head_read, _unread_heads

ORG, NS = "acme", "eng"
DEFERRED_AT = datetime(2026, 12, 1, 12, 0, 0, 500_000, tzinfo=UTC)
OLDER = 1_764_590_000_000_000_000  # a version before DEFERRED_AT
IN_THE_MS = (DEFERRED_AT.replace(microsecond=0) - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(
    milliseconds=1
) * 1_000_000 + 500_000_000  # in the deferral's millisecond


def _hash(uri: str) -> str:
    return hashlib.sha256(uri.encode()).hexdigest()


def _keyed(uri: str) -> str:
    """The hash the release's audit row names `uri` by."""
    return removal_audit.address_hmac(ORG, NS, uri)


def record(
    uri: str,
    cause: str = "store_retired",
    *,
    source: str = "drive",
    kind: str = "",
    change_id: str = "",
    rule_id: str = "",
    removal_id: str = "",
) -> Removal:
    restorable = cause in ("source_retired", "store_retired", "copy_expired")
    return Removal(
        removal_id=removal_id or (f"hold:{cause}" if restorable else f"r-{uri}"),
        kind=kind or ("restorable" if restorable else "privacy"),
        cause=cause,
        state="deferred",
        source_name=source,
        item_type="",
        item_time=None,
        hold_ids=(7,),
        pass_id="",
        source_uri=uri,
        address_sha256=_hash(uri),
        change_id=change_id,
        rule_id=rule_id,
        changed_at=DEFERRED_AT,
    )


@dataclass
class Head:
    source_uri: str
    tags: list[str]
    version: int = OLDER
    actor: str = SYNC_WORKER_ACTOR
    superseded_at: datetime | None = None


@dataclass
class Leg:
    records: dict[tuple[str, str], list[Removal]] = field(default_factory=dict)
    holds: dict[tuple[str, str], HeldSet] = field(default_factory=dict)
    unreadable: set[tuple[str, str]] = field(default_factory=set)
    heads: dict[str, Head] = field(default_factory=dict)
    sources: dict[str, SimpleNamespace] = field(default_factory=dict)
    deletes: list[list[str]] = field(default_factory=list)
    refuse: bool = False
    busy: set[str] = field(default_factory=set)  # namespaces whose bulk delete is busy
    broken: dict[str, Exception] = field(default_factory=dict)  # namespace: its head read's error
    audits: list[dict[str, Any]] = field(default_factory=list)
    privacy: list[dict[str, Any]] = field(default_factory=list)
    reads: list[tuple[tuple[str, str], str, int]] = field(default_factory=list)
    facts_reads: list[list[str]] = field(default_factory=list)  # the addresses of each
    handed: list[dict[str, Any]] = field(default_factory=list)  # the facts each write was handed
    param_reads: list[tuple[str, ...]] = field(default_factory=list)
    source_reads: list[str] = field(default_factory=list)
    versions: dict[tuple[str, str], int] = field(default_factory=dict)
    scrubbed: list[tuple[str, str, int, int]] = field(default_factory=list)
    scrub_deletes: list[tuple[str, str, dict[int, int]]] = field(default_factory=list)
    scrub_fails: set[str] = field(default_factory=set)  # namespaces whose scrub fails
    owners: dict[str, str] = field(default_factory=dict)  # mirror -> the namespace it serves
    source_namespaces: list[str] = field(default_factory=list)  # where each row was read

    def add(self, *recs: Removal, org: str = ORG, ns: str = NS) -> None:
        self.records.setdefault((org, ns), []).extend(recs)

    def state(self, uri: str, ns: str = NS) -> str:
        return next(r.state for r in self.records[(ORG, ns)] if r.source_uri == uri)

    def head(self, uri: str, source: str = "drive", **kw: Any) -> None:
        self.heads[uri] = Head(uri, [source_tag(source)], **kw)

    # ---- the fakes ----

    async def held_set(self, org: str, ns: str) -> HeldSet:
        if (org, ns) in self.unreadable:
            raise HoldsUnreadable("down")
        return self.holds.get((org, ns), HeldSet({}, {}))

    async def free_deferred(
        self,
        org: str,
        ns: str,
        *,
        holds: Any,
        after: tuple[str, str],
        upto: str,
        limit: int,
        ch: Any = None,
    ) -> list[Removal]:
        self.reads.append((after, upto, limit))
        held = self.holds.get((org, ns), HeldSet({}, {}))
        rows = sorted(
            (
                r
                for r in self.records.get((org, ns), [])
                if r.state == "deferred"
                and (r.address_sha256, r.removal_id) > after
                and r.address_sha256 < upto
                and not held.covers(r.source_name or None, r.source_uri)
            ),
            key=lambda r: (r.address_sha256, r.removal_id),
        )
        return rows[:limit]

    async def set_state(
        self,
        org: str,
        ns: str,
        removals: Sequence[Removal],
        state: str,
        *,
        hold_ids: Sequence[int] = (),
        pass_id: str = "",
        heads: Mapping[str, Any] | None = None,
    ) -> list[Removal]:
        for r in removals:
            assert state in TRANSITIONS[r.state]
        if heads is not None:
            self.handed.append(dict(heads))
        keys = {(r.address_sha256, r.removal_id) for r in removals}
        stored = self.records.get((org, ns), [])
        self.records[(org, ns)] = [
            replace(r, state=state) if (r.address_sha256, r.removal_id) in keys else r
            for r in stored
        ]
        return list(removals)

    async def latest_source(self, org: str, ns: str, name: str) -> Any:
        self.source_reads.append(name)
        self.source_namespaces.append(ns)
        return None if ns in self.owners else self.sources.get(name)  # a mirror holds no row

    async def owners_of(self, keys: Sequence[tuple[str, str]]) -> dict[tuple[str, str], str]:
        return {(o, m): self.owners[m] for o, m in keys if m in self.owners}

    async def get_many_by_uris(
        self, org: str, ns: str, uris: list[str], *, include_superseded: bool = False
    ) -> list[Head]:
        if ns in self.broken:
            raise self.broken[ns]
        return [self.heads[u] for u in uris if u in self.heads]

    async def bulk_delete(self, input: Any, *, review_route: str = "") -> None:
        if self.refuse:
            raise LegalHoldError("held", held_count=1)
        if input.namespace in self.busy:
            raise OverloadedError("busy", retry_after_s=2, reason="source_busy")
        self.deletes.append(list(input.source_uris))
        for u in input.source_uris:
            self.heads.pop(u, None)

    async def emit(self, event_type: str, **kw: Any) -> str:
        self.audits.append({"event_type": event_type, **kw})
        return ""

    async def head_facts(self, org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        self.facts_reads.append(list(uris))
        return {
            u: SimpleNamespace(version=h.version, deleted=h.superseded_at is not None)
            for u in uris
            if (h := self.heads.get(u)) is not None
        }

    async def privacy_remove(self, org: str, ns: str, uris: Sequence[str], **kw: Any) -> Any:
        self.privacy.append({"uris": list(uris), **kw})
        keys = set(uris)
        self.records[(org, ns)] = [
            replace(r, state="removed") if r.source_uri in keys else r
            for r in self.records[(org, ns)]
        ]
        return document_removals.RemoveResult(removed=list(uris))

    async def deferred_namespaces(self) -> dict[tuple[str, str], int]:
        return {
            k: self.versions.get(k, 1)
            for k, recs in self.records.items()
            if any(r.state == "deferred" for r in recs)
        }

    async def holds_versions(self, pairs: Sequence[tuple[str, str]]) -> dict[tuple[str, str], int]:
        return {}

    async def held_params_of(self, org: str, namespaces: Sequence[str]) -> dict[str, Any]:
        self.param_reads.append(tuple(namespaces))
        return held_params(org, namespaces, owners={})

    async def scrubbed_with_older(self, limit: int) -> list[tuple[str, str, int, int]]:
        return list(self.scrubbed)

    async def delete_older_versions(self, org: str, ns: str, newest: Mapping[int, int]) -> int:
        if ns in self.scrub_fails:
            raise ConnectionError("down")
        self.scrub_deletes.append((org, ns, dict(newest)))
        return 2 * len(newest)


@pytest.fixture
def leg(monkeypatch: pytest.MonkeyPatch) -> Leg:
    w = Leg()
    monkeypatch.setattr(legal_holds, "held_set", w.held_set)
    monkeypatch.setattr(hold_release.removals_store, "free_deferred", w.free_deferred)
    monkeypatch.setattr(document_removals, "set_state", w.set_state)
    monkeypatch.setattr(document_removals, "privacy_remove", w.privacy_remove)
    monkeypatch.setattr(document_removals, "deferred_namespaces", w.deferred_namespaces)
    monkeypatch.setattr(hold_release.sources_store, "latest_source", w.latest_source)
    monkeypatch.setattr(hold_release.mirrors_store, "owners_of", w.owners_of)
    monkeypatch.setattr(hold_release.documents, "get_many_by_uris", w.get_many_by_uris)
    monkeypatch.setattr(hold_release.writes, "handle_knowledge_bulk_delete", w.bulk_delete)
    monkeypatch.setattr(hold_release.audit, "emit", w.emit)
    monkeypatch.setattr(hold_release.document_state, "head_facts", w.head_facts)
    monkeypatch.setattr(hold_release.holds_store, "holds_versions", w.holds_versions)
    monkeypatch.setattr(hold_release.holds_store, "held_params_of", w.held_params_of)
    monkeypatch.setattr(hold_release.holds_store, "scrubbed_with_older", w.scrubbed_with_older)
    monkeypatch.setattr(hold_release.holds_store, "delete_older_versions", w.delete_older_versions)
    return w


def run_ns(
    w: Leg, *, ns: str = NS, start: str = "0" * 64, result: hold_release.LegResult | None = None
) -> tuple[bool | None, hold_release.LegResult]:
    """One page of `ns`. A caller that reads the counts of a page that raises hands its
    own `result`."""
    counts = hold_release.LegResult() if result is None else result

    async def go() -> bool | None:
        held = await legal_holds.held_set(ORG, ns)
        return await hold_release.run_namespace(
            ORG, ns, held, start=start, pass_id="p_test", result=counts
        )

    return asyncio.run(go()), counts


# ---- imports and the registry ----


@pytest.mark.parametrize(
    "first", ["server.knowledge.app.legal_holds", "server.knowledge.app.hold_release"]
)
def test_either_module_of_the_cycle_imports_first(first: str) -> None:
    done = run_inner([sys.executable, "-c", f"import {first}"])
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_three_causes_are_registered_after_importing_the_leg_alone() -> None:
    code = (
        "from server.knowledge.app import hold_release as h\n"
        "assert all(h.evaluator_for(None, c) for c in "
        "('source_retired', 'store_retired', 'copy_expired'))\n"
        "assert h.evaluator_for(None, 'optout') is None\n"
        "assert not hasattr(h, 'EVALUATORS')\n"
    )
    done = run_inner([sys.executable, "-c", code])
    assert done.returncode == 0, done.stdout + done.stderr


def test_register_refuses_a_duplicate_and_an_unknown_cause() -> None:
    async def ev(src: Any, recs: Any) -> dict[str, Any]:
        return {}

    with pytest.raises(ValueError):
        hold_release.register("*", "store_retired", ev)
    with pytest.raises(ValueError):
        hold_release.register("*", "not_a_cause", ev)


def test_a_module_run_again_replaces_its_own_evaluators(monkeypatch: pytest.MonkeyPatch) -> None:
    # The unit conftest drops a module from sys.modules after a test leaves a double
    # bound in it; the next import runs it again while hold_release keeps its entries.
    import server.knowledge.app as app_package
    from server.knowledge.app import source_governance as first

    monkeypatch.setattr(hold_release, "_EVALUATORS", dict(hold_release._EVALUATORS))
    monkeypatch.delitem(sys.modules, first.__name__)
    monkeypatch.setattr(app_package, "source_governance", first)
    again = importlib.import_module(first.__name__)
    assert again is not first
    assert hold_release._EVALUATORS[("*", "retention")] is again.retention_verdicts


def test_a_kinds_own_evaluator_beats_every_kinds(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slack(src: Any, recs: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(hold_release, "_EVALUATORS", dict(hold_release._EVALUATORS))
    hold_release.register("slack", "store_retired", slack)
    star = hold_release._EVALUATORS[("*", "store_retired")]
    assert hold_release.evaluator_for(SimpleNamespace(kind="slack"), "store_retired") is slack
    assert hold_release.evaluator_for(SimpleNamespace(kind="gdrive"), "store_retired") is star
    assert hold_release.evaluator_for(None, "store_retired") is star


def test_evaluator_modules_are_imported_before_the_first_namespace(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded: list[str] = []
    monkeypatch.setattr(hold_release, "EVALUATOR_MODULES", ("tests.unit.no_such",))
    monkeypatch.setattr(hold_release, "_loaded", set())
    monkeypatch.setattr(hold_release.importlib, "import_module", loaded.append)
    _run_pass(leg)
    assert loaded == ["tests.unit.no_such"]


# ---- one namespace ----


def test_the_sync_workers_unchanged_write_is_retired(leg: Leg) -> None:
    leg.add(record("u1"))
    leg.head("u1")
    more, result = run_ns(leg)
    assert more and result.released == 1 and leg.state("u1") == "removed"
    assert leg.deletes == [["u1"]]
    (row,) = leg.audits
    assert row["actor"] == SYNC_WORKER_ACTOR and row["subject"]["documents"] == 1
    assert row["subject"]["reason"] == "legal_hold_released"
    assert row["subject"]["address_hmacs"] == [_keyed("u1")]
    assert _hash("u1") not in str(row)
    # The record named no mechanism: the row names its cause's, as its rewrite does.
    assert row["subject"]["mechanism"] == "lookup"


def test_the_release_names_how_each_retirement_it_carries_out_was_decided(leg: Leg) -> None:
    """Fails when the release's `knowledge.delete` row drops how its records say the
    retirement was decided, or one row covers retirements decided apart."""
    listing = Decided("listing", 3, listing_digest(["f1", "f2", "f3"]), "ab" * 32)
    leg.add(
        replace(record("u1"), **listing.columns()),
        replace(record("u2"), **listing.columns()),
        replace(record("u3"), **Decided("feed").columns()),
    )
    for u in ("u1", "u2", "u3"):
        leg.head(u)
    run_ns(leg)
    subjects = {row["subject"]["mechanism"]: row["subject"] for row in leg.audits}
    assert {m: s["documents"] for m, s in subjects.items()} == {"listing": 2, "feed": 1}
    assert {k: subjects["listing"][k] for k in listing.subject()} == listing.subject()
    assert "listing_digest" not in subjects["feed"]


@pytest.mark.parametrize(
    "head",
    [
        {"version": IN_THE_MS},  # written in the deferral's millisecond
        {"actor": "human:ana@acme.com"},  # a person's rewrite
        {"version": OLDER * 2},  # a newer sync write
        {"tags": ["source:other"]},  # the source's tag gone
        {"superseded_at": DEFERRED_AT},  # deleted
    ],
)
def test_a_changed_head_cancels_the_retirement(leg: Leg, head: dict[str, Any]) -> None:
    leg.add(record("u1"))
    leg.heads["u1"] = Head("u1", head.pop("tags", [source_tag("drive")]), **head)
    more, result = run_ns(leg)
    assert more and result.cancelled == 1 and leg.state("u1") == "cancelled"
    assert leg.deletes == [] and leg.audits == []


def test_an_absent_head_cancels_the_retirement(leg: Leg) -> None:
    leg.add(record("u1"))
    run_ns(leg)
    assert leg.state("u1") == "cancelled" and leg.deletes == []


def test_a_mixed_batch_deletes_only_the_sync_owned_heads(leg: Leg) -> None:
    leg.add(record("u1"), record("u2"), record("u3"))
    for u in ("u1", "u2", "u3"):
        leg.head(u)
    leg.heads["u2"].actor = "human:ana@acme.com"
    run_ns(leg)
    assert [sorted(d) for d in leg.deletes] == [["u1", "u3"]]
    assert [leg.state(u) for u in ("u1", "u2", "u3")] == ["removed", "cancelled", "removed"]
    (row,) = leg.audits
    assert row["subject"]["documents"] == 2
    assert sorted(row["subject"]["address_hmacs"]) == sorted([_keyed("u1"), _keyed("u3")])


def test_a_hold_placed_since_keeps_the_records_deferred(leg: Leg) -> None:
    leg.add(record("u1"))
    leg.head("u1")
    leg.refuse = True
    more, result = run_ns(leg)
    assert not more and leg.state("u1") == "deferred" and result.released == 0


def test_a_record_still_covered_is_untouched(leg: Leg) -> None:
    leg.add(record("u1"))
    leg.head("u1")
    leg.holds[(ORG, NS)] = HeldSet({}, {"u1": (9,)})
    more, _ = run_ns(leg)
    assert not more and leg.state("u1") == "deferred" and leg.deletes == []


def test_a_queue_record_is_cancelled_without_an_evaluator(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []
    monkeypatch.setattr(hold_release, "evaluator_for", lambda src, cause: asked.append(cause))
    leg.add(record("u1", "copy_expired", change_id=hold_release.QUEUE))
    run_ns(leg)
    assert leg.state("u1") == "cancelled" and asked == []


@pytest.mark.parametrize(("active", "state"), [(True, "cancelled"), (False, "removed")])
def test_a_removed_sources_documents_go_while_it_stays_removed(
    leg: Leg, active: bool, state: str
) -> None:
    leg.sources["drive"] = SimpleNamespace(kind="gdrive", active=active)
    leg.add(record("u1", "source_retired"))
    leg.head("u1")
    run_ns(leg)
    assert leg.state("u1") == state


def test_one_source_read_per_group(leg: Leg) -> None:
    leg.add(record("u1"), record("u2"), record("u3", "source_retired"))
    run_ns(leg)
    assert leg.source_reads == ["drive"]


def test_no_evaluator_keeps_the_records_and_logs_once(
    leg: Leg, caplog: pytest.LogCaptureFixture
) -> None:
    leg.add(record("u1", "optout"), record("u2", "optout"))
    with caplog.at_level(logging.INFO, logger=hold_release.__name__):
        more, result = run_ns(leg)
    assert not more and result.kept == 2 and leg.privacy == []
    assert sum("no evaluator" in r.getMessage() for r in caplog.records) == 1


def test_a_failing_evaluator_keeps_its_group_and_the_others_run(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = hold_release.evaluator_for

    async def boom(src: Any, recs: Any) -> dict[str, Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr(
        hold_release,
        "evaluator_for",
        lambda src, cause: boom if cause == "source_retired" else real(src, cause),
    )
    leg.add(record("u1", "source_retired"), record("u2"))
    leg.head("u2")
    _, result = run_ns(leg)
    assert leg.state("u1") == "deferred" and leg.state("u2") == "removed"
    assert result.kept == 1 and result.released == 1


def test_a_missing_verdict_keeps_the_record(leg: Leg, monkeypatch: pytest.MonkeyPatch) -> None:
    async def silent(src: Any, recs: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(hold_release, "evaluator_for", lambda src, cause: silent)
    leg.add(record("u1"))
    _, result = run_ns(leg)
    assert result.kept == 1 and leg.state("u1") == "deferred"


def _removing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def remove(src: Any, recs: Sequence[Removal]) -> dict[str, Any]:
        return {r.removal_id: "remove" for r in recs}

    monkeypatch.setattr(hold_release, "evaluator_for", lambda src, cause: remove)


def test_a_privacy_removal_with_a_live_head_goes_through_privacy_remove(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    _removing(monkeypatch)
    leg.holds[(ORG, NS)] = HeldSet({"other": (9,)}, {})
    leg.add(
        record("u1", "optout", rule_id="r1"),
        record("u2", "optout", rule_id="r1"),
        record("u3", "optout", rule_id="r2"),
    )
    for u in ("u1", "u2", "u3"):
        leg.head(u)
    _, result = run_ns(leg)
    assert sorted((sorted(c["uris"]), c["rule_id"]) for c in leg.privacy) == [
        (["u1", "u2"], "r1"),
        (["u3"], "r2"),
    ]
    assert all(c["held"] is leg.holds[(ORG, NS)] for c in leg.privacy)
    assert all("removal_id" not in c for c in leg.privacy) and result.released == 3
    # Records that named no mechanism are removed as their cause decides.
    assert {c["decided"] for c in leg.privacy} == {Decided("opt_out")}


def test_a_privacy_removal_of_a_deleted_head_is_written_removed(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    _removing(monkeypatch)
    leg.add(record("u1", "optout"), record("u2", "optout"))
    leg.head("u1", superseded_at=DEFERRED_AT)
    run_ns(leg)
    assert leg.state("u1") == leg.state("u2") == "removed" and leg.privacy == []


# ---- the second judgement of a group, right before its privacy removal ----

ONE, TWO = "doc://made-up/one", "doc://made-up/two"
THREE, FOUR = "doc://made-up/three", "doc://made-up/four"


def _ordered(
    leg: Leg,
    monkeypatch: pytest.MonkeyPatch,
    *answers: str,
    scopes: list[tuple[bool, bool]] | None = None,
) -> list[tuple[Any, ...]]:
    """The reads and acts of a page in the order the leg makes them. Each name the `leg`
    fixture bound for a registry read, a facts read, a write of records, a bulk delete and
    a privacy removal is stood in for again by a wrapper of the `Leg` method that notes an
    event and passes its arguments through; a write of no record is not noted. The
    evaluator of `optout` is a stand-in that notes the addresses it is asked about and
    answers each record its call's entry of `answers`, taken in turn and round again
    (`remove` when none is given; `fail` raises). Every other cause keeps its registered
    evaluator. A case that hands `scopes` finds there, for each call of the stand-in,
    whether it ran inside `ch.sequential_reads()` and inside `ch.decision_reads()`."""
    events: list[tuple[Any, ...]] = []
    turn = itertools.cycle(answers or ("remove",))
    registered = hold_release.evaluator_for

    async def row(org: str, ns: str, name: str) -> Any:
        events.append(("row", ns, name))
        return await leg.latest_source(org, ns, name)

    async def served(keys: Sequence[tuple[str, str]]) -> dict[tuple[str, str], str]:
        events.append(("mirror",))
        return await leg.owners_of(keys)

    async def facts(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        events.append(("facts", sorted(uris)))
        return await leg.head_facts(org, ns, uris)

    async def write(
        org: str, ns: str, removals: Sequence[Removal], state: str, **kw: Any
    ) -> list[Removal]:
        if removals:
            events.append((state, sorted(r.source_uri for r in removals)))
        return await leg.set_state(org, ns, removals, state, **kw)

    async def delete(input: Any, **kw: Any) -> None:
        events.append(("delete", sorted(input.source_uris)))
        await leg.bulk_delete(input, **kw)

    async def remove(org: str, ns: str, uris: Sequence[str], **kw: Any) -> Any:
        events.append(("privacy", sorted(uris), kw["source"]))
        return await leg.privacy_remove(org, ns, uris, **kw)

    async def judge(src: Any, recs: Sequence[Removal]) -> dict[str, Any]:
        events.append(("judge", sorted(r.source_uri for r in recs)))
        if scopes is not None:
            scopes.append((ch.sequential_reads_active(), ch.decision_reads_var.get()))
        if (answer := next(turn)) == "fail":
            raise RuntimeError("down")
        return {r.removal_id: answer for r in recs}

    monkeypatch.setattr(hold_release.sources_store, "latest_source", row)
    monkeypatch.setattr(hold_release.mirrors_store, "owners_of", served)
    monkeypatch.setattr(hold_release.document_state, "head_facts", facts)
    monkeypatch.setattr(document_removals, "set_state", write)
    monkeypatch.setattr(hold_release.writes, "handle_knowledge_bulk_delete", delete)
    monkeypatch.setattr(document_removals, "privacy_remove", remove)
    monkeypatch.setattr(
        hold_release,
        "evaluator_for",
        lambda src, cause: judge if cause == "optout" else registered(src, cause),
    )
    return events


def test_a_privacy_removal_follows_a_second_judgement_of_its_group_made_after_the_cancels_and_retirements_of_its_page(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the page's cancel and its bulk delete, the leg reads the row of `plans` again,
    asks the group's evaluator again about the two records it answered remove, and only
    then removes them: the facts read, the write of the record with no head and the
    privacy removal, which is handed the row the second read answered. Both calls of the
    evaluator run outside `sequential_reads()` and inside `decision_reads()`."""
    scopes: list[tuple[bool, bool]] = []
    events = _ordered(leg, monkeypatch, scopes=scopes)
    leg.sources["plans"] = KnowledgeSource(ORG, NS, "plans", "slack", "s-1", active=False)
    again = replace(leg.sources["plans"], source_id="s-2")  # what the second read answers
    noted_delete = hold_release.writes.handle_knowledge_bulk_delete

    async def delete(input: Any, **kw: Any) -> None:
        await noted_delete(input, **kw)
        leg.sources["plans"] = again

    monkeypatch.setattr(hold_release.writes, "handle_knowledge_bulk_delete", delete)
    leg.add(
        record(THREE, "copy_expired", change_id=hold_release.QUEUE),
        record(ONE),
        record(TWO, "optout", source="plans"),
        record(FOUR, "optout", source="plans"),
    )
    leg.head(ONE)
    leg.head(TWO, "plans")
    more, result = run_ns(leg)
    both = sorted([TWO, FOUR])
    assert events.index(("cancelled", [THREE])) < events.index(("delete", [ONE]))
    assert events[events.index(("delete", [ONE])) :] == [
        ("delete", [ONE]),
        ("removed", [ONE]),
        ("row", NS, "plans"),
        ("judge", both),
        ("facts", both),
        ("removed", [FOUR]),
        ("privacy", [TWO], again),
    ]
    assert events.count(("judge", both)) == 2 and scopes == [(False, True), (False, True)]
    assert [leg.state(u) for u in (ONE, TWO, THREE, FOUR)] == [
        "removed",
        "removed",
        "cancelled",
        "removed",
    ]
    assert more is True and (result.released, result.cancelled, result.kept) == (3, 1, 0)


def test_a_record_its_second_judgement_does_not_answer_remove_stays_deferred(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row of `plans` reads active with its opt-out reaction cleared once the page's
    bulk delete ran: the registered evaluator answers the second judgement cancel, so the
    record stays `deferred`, is counted `kept`, and nothing is removed for privacy."""
    from server.knowledge.domain.source_controls import Controls

    reaction = ["no_entry_sign"]

    async def controls_of(src: KnowledgeSource) -> Controls:
        return Controls(src.source_id, optout_reaction=reaction[0])

    async def delete(input: Any, **kw: Any) -> None:
        await leg.bulk_delete(input, **kw)
        leg.sources["plans"] = replace(leg.sources["plans"], active=True)
        reaction[0] = ""

    monkeypatch.setattr(slack_release.source_controls, "controls_of", controls_of)
    monkeypatch.setattr(hold_release.writes, "handle_knowledge_bulk_delete", delete)
    leg.sources["plans"] = KnowledgeSource(ORG, NS, "plans", "slack", "s-1", active=False)
    leg.add(record(ONE), record(TWO, "optout", source="plans"))
    leg.head(ONE)
    leg.head(TWO, "plans")
    more, result = run_ns(leg)
    assert (leg.state(ONE), leg.state(TWO)) == ("removed", "deferred") and leg.privacy == []
    assert more is True and (result.released, result.cancelled, result.kept) == (1, 0, 1)
    assert sorted(leg.source_reads) == ["drive", "plans", "plans"]


def test_a_page_whose_second_judgement_alone_kept_a_record_leaves_its_namespace_unfinished(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page that closed no record and whose second judgement kept two answers None: no
    facts read, no write and no removal follow, and a pass over the namespace keeps its
    round dirty without being behind."""
    events = _ordered(leg, monkeypatch, "remove", "cancel")
    leg.add(record(ONE, "optout", source="plans"), record(TWO, "optout", source="plans"))
    leg.head(ONE, "plans")
    leg.head(TWO, "plans")
    more, result = run_ns(leg)
    assert more is None and result.kept == 2
    assert leg.state(ONE) == leg.state(TWO) == "deferred"
    assert events == [("row", NS, "plans"), ("judge", [ONE, TWO])] * 2
    r = _run_pass(leg)
    assert r.kept == 2 and not r.behind and hold_release.parse_cursor(r.cursor).since == 0
    assert leg.state(ONE) == leg.state(TWO) == "deferred" and leg.privacy == []


def test_a_second_read_of_a_source_row_that_fails_removes_nothing_of_its_group_and_is_noted(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second read of the row of `plans` raises: the cancel and the retirement the page
    wrote stand, the record of `plans` stays `deferred` with nothing removed for privacy,
    and the pass notes the namespace."""
    noted = _noting(monkeypatch)
    _removing(monkeypatch)
    leg.add(
        record(ONE, "copy_expired", change_id=hold_release.QUEUE),
        record(TWO),
        record(THREE, "optout", source="plans"),
    )
    leg.head(TWO)
    leg.head(THREE, "plans")
    read: list[str] = []

    async def row(org: str, ns: str, name: str) -> Any:
        read.append(name)
        if read.count("plans") == 2:
            raise ConnectionError("down")
        return await leg.latest_source(org, ns, name)

    monkeypatch.setattr(hold_release.sources_store, "latest_source", row)
    r = _run_pass(leg)
    assert [leg.state(u) for u in (ONE, TWO, THREE)] == ["cancelled", "removed", "deferred"]
    assert noted == ["release leg namespace"] and leg.privacy == []
    assert (r.released, r.cancelled) == (1, 1) and read.count("plans") == 2


def test_a_second_read_that_fails_leaves_the_groups_removed_before_it_and_removes_none_after_it(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a page of three groups the second read of the middle group's row raises: the
    first group's record stays `removed`, the records of the middle and the last group stay
    `deferred`, the last group's row is not read again, and the pass notes the namespace."""
    noted = _noting(monkeypatch)
    _removing(monkeypatch)
    # The page starts at the first key, so its groups are judged in the order of their hashes.
    monkeypatch.setattr(hold_release.secrets, "token_hex", lambda n: "0" * 2 * n)
    groups = sorted([("plans", ONE), ("drive", TWO), ("notes", THREE)], key=lambda g: _hash(g[1]))
    for name, uri in groups:
        leg.add(record(uri, "optout", source=name))
        leg.head(uri, name)
    (_, first), (middle, second), (last, third) = groups
    read: list[str] = []

    async def row(org: str, ns: str, name: str) -> Any:
        read.append(name)
        if name == middle and read.count(middle) == 2:
            raise ConnectionError("down")
        return await leg.latest_source(org, ns, name)

    monkeypatch.setattr(hold_release.sources_store, "latest_source", row)
    r = _run_pass(leg)
    assert [leg.state(u) for u in (first, second, third)] == ["removed", "deferred", "deferred"]
    assert [c["uris"] for c in leg.privacy] == [[first]] and r.released == 1
    assert noted == ["release leg namespace"] and read.count(last) == 1


def test_a_second_judgement_whose_evaluator_fails_keeps_its_records(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The group's evaluator raises when it is asked the second time: the record stays
    `deferred` and is counted `kept`, the failure is noted under its cause, and the page
    answers None."""
    noted = _noting(monkeypatch)
    _ordered(leg, monkeypatch, "remove", "fail")
    leg.add(record(ONE, "optout", source="plans"))
    leg.head(ONE, "plans")
    more, result = run_ns(leg)
    assert more is None and result.kept == 1 and leg.state(ONE) == "deferred"
    assert noted == ["release evaluator optout"] and leg.privacy == []


def test_a_mirrors_second_judgement_reads_the_row_in_the_namespace_it_serves(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mirror's record of `credential_revoked` is judged both times by the row read in
    the namespace the mirror serves, which the page reads once."""
    events = _ordered(leg, monkeypatch)
    leg.owners[MIRROR] = NS
    leg.add(record(ONE, "credential_revoked"), ns=MIRROR)
    leg.head(ONE)
    more, result = run_ns(leg, ns=MIRROR)
    assert leg.state(ONE, ns=MIRROR) == "removed" and more is True and result.released == 1
    assert leg.source_namespaces == [NS, NS] and events.count(("mirror",)) == 1
    assert events[-2:] == [("facts", [ONE]), ("privacy", [ONE], None)]


def test_each_group_of_a_page_is_judged_again_right_before_its_own_removal(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page of two groups judges both, then takes them in the order it judged them: for
    each, the row of its source, its second judgement, its facts read and its removal,
    before the next group's row is read again."""
    events = _ordered(leg, monkeypatch)
    leg.add(record(ONE, "optout", source="plans"), record(TWO, "optout"))
    leg.head(ONE, "plans")
    leg.head(TWO)
    more, result = run_ns(leg)
    groups = sorted([("plans", ONE), ("drive", TWO)], key=lambda g: _hash(g[1]))
    judged = [[("row", NS, name), ("judge", [uri])] for name, uri in groups]
    removed = [[("facts", [uri]), ("privacy", [uri], None)] for _, uri in groups]
    assert events == [*judged[0], *judged[1], *judged[0], *removed[0], *judged[1], *removed[1]]
    assert leg.facts_reads == [[uri] for _, uri in groups]
    assert more is True and result.released == 2 and result.kept == 0


def test_a_record_whose_address_an_earlier_group_of_its_page_removed_is_marked_removed_by_the_record_alone(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two groups of a page hold a record at one address. The first is judged again and
    removed for privacy; the second, judged again after that removal, reads its head
    deleted and its record is written `removed` with no second privacy removal."""
    events = _ordered(leg, monkeypatch)
    judge = hold_release.evaluator_for(None, "optout")  # the noting stand-in, for both causes
    monkeypatch.setattr(hold_release, "evaluator_for", lambda src, cause: judge)
    noted_removal = document_removals.privacy_remove

    async def removal(org: str, ns: str, uris: Sequence[str], **kw: Any) -> Any:
        # As the removal does: it closes the record of its cause alone and deletes the head.
        others = {r.removal_id: r for r in leg.records[(org, ns)] if r.cause != kw["cause"]}
        removed = await noted_removal(org, ns, uris, **kw)
        leg.records[(org, ns)] = [others.get(r.removal_id, r) for r in leg.records[(org, ns)]]
        leg.head(ONE, "plans", superseded_at=DEFERRED_AT)
        return removed

    monkeypatch.setattr(document_removals, "privacy_remove", removal)
    leg.add(
        record(ONE, "optout", source="plans", removal_id="r-1"),
        record(ONE, "retention", source="plans", removal_id="r-2"),
    )
    leg.head(ONE, "plans")
    more, result = run_ns(leg)
    again = [("row", NS, "plans"), ("judge", [ONE]), ("facts", [ONE])]
    assert events == [
        ("row", NS, "plans"),
        ("judge", [ONE]),
        ("judge", [ONE]),
        *again,
        ("privacy", [ONE], None),
        *again,
        ("removed", [ONE]),
    ]
    assert [(c["uris"], c["cause"]) for c in leg.privacy] == [([ONE], "optout")]
    assert [r.state for r in leg.records[(ORG, NS)]] == ["removed", "removed"]
    assert more is True and result.released == 2 and result.kept == 0


# ---- a head above the row the release read (the Postgres authority) ----


# Fails when the release marks a record removed by the record alone before it asks about
# the head of its address, or asks about an address the removal asks about itself.
@pytest.mark.parametrize("deleted", [False, True], ids=["no head", "a deleted head"])
def test_a_release_is_refused_before_it_marks_a_record_removed_while_its_address_has_a_head_above_the_row_it_read(
    leg: Leg, monkeypatch: pytest.MonkeyPatch, deleted: bool
) -> None:
    _removing(monkeypatch)
    read = _head_read(monkeypatch, "u1", (ORG, NS))
    leg.add(record("u1", "optout"), record("u2", "optout"))
    if deleted:
        leg.head("u1", superseded_at=DEFERRED_AT)
    leg.head("u2")
    with pytest.raises(HeadMoved) as refused:
        run_ns(leg)
    assert (refused.value.source_uri, refused.value.status_code) == ("u1", 409)
    assert leg.state("u1") == leg.state("u2") == "deferred" and leg.privacy == []
    assert read.reads == [{"u1": OLDER if deleted else 0}]


# Fails when the release cancels a record before it asks about the head of its address.
@pytest.mark.parametrize(
    "queue", [True, False], ids=["a queue record", "a retirement whose head is absent"]
)
def test_a_release_is_refused_before_it_cancels_a_record_while_its_address_has_a_head_above_the_row_it_read(
    leg: Leg, monkeypatch: pytest.MonkeyPatch, queue: bool
) -> None:
    monkeypatch.setattr(hold_release.pg, "enabled", lambda: True)
    read = _head_read(monkeypatch, "u1", (ORG, NS))
    leg.add(record("u1", "copy_expired", change_id=hold_release.QUEUE) if queue else record("u1"))
    with pytest.raises(HeadMoved) as refused:
        run_ns(leg)
    assert (refused.value.source_uri, refused.value.status_code) == ("u1", 409)
    assert leg.state("u1") == "deferred" and leg.deletes == []
    assert (leg.facts_reads, read.reads) == ([["u1"]], [{"u1": 0}])


# Fails when a refusal of the records the release marks removed takes back the cancels or
# the retirements of its page, or an arm asks about an address it does not close itself.
def test_a_release_refused_at_a_record_it_marks_removed_keeps_the_cancels_of_its_page(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hold_release.pg, "enabled", lambda: True)
    _removing(monkeypatch)
    read = _head_read(monkeypatch, "u2", (ORG, NS))
    leg.add(
        record("u1", "copy_expired", change_id=hold_release.QUEUE),
        record("u2", "optout"),
        record("u3"),
    )
    leg.head("u3")  # the sync worker's unchanged write: the page retires it
    result = hold_release.LegResult()
    with pytest.raises(HeadMoved) as refused:
        run_ns(leg, result=result)
    assert refused.value.source_uri == "u2"
    assert (leg.state("u1"), leg.state("u2")) == ("cancelled", "deferred")
    assert leg.state("u3") == "removed" and leg.deletes == [["u3"]]
    assert [row["subject"]["address_hmacs"] for row in leg.audits] == [[_keyed("u3")]]
    assert (result.cancelled, result.released) == (1, 1)
    assert read.reads == [{"u1": 0}, {"u2": 0}]


# Fails when a page that closes no record itself pays a facts read or a head read for it.
def test_a_release_page_that_closes_no_record_itself_asks_about_no_head(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hold_release.pg, "enabled", lambda: True)
    _removing(monkeypatch)
    read = _head_read(monkeypatch, "u1", (ORG, NS))
    leg.add(record("u1", "optout"))
    leg.head("u1")
    _, result = run_ns(leg)
    assert leg.state("u1") == "removed" and result.released == 1
    # The one facts read is the removal step's own: the cancel sent none.
    assert (leg.facts_reads, read.reads) == ([["u1"]], [])


def test_under_the_clickhouse_authority_a_release_that_cancels_sends_no_facts_read_and_no_head_read(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hold_release.pg, "enabled", lambda: False)
    read = _head_read(monkeypatch, "u1", (ORG, NS))
    leg.add(record("u1", "copy_expired", change_id=hold_release.QUEUE))
    _, result = run_ns(leg)
    assert leg.state("u1") == "cancelled" and result.cancelled == 1
    assert (leg.facts_reads, read.reads) == ([], [])


# Fails when the release writes its records of a deleted or absent head without the facts
# it read of them, or hands facts to a cancel or to the retirement of a page.
def test_a_release_hands_the_write_of_its_removed_records_the_facts_it_read(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    _removing(monkeypatch)
    leg.add(
        record("u1", "optout"),
        record("u2", "optout"),
        record("u3", "optout"),
        record("u4", "copy_expired", change_id=hold_release.QUEUE),
        record("u5"),
    )
    leg.head("u1", superseded_at=DEFERRED_AT)
    leg.head("u3")
    leg.head("u5")  # the sync worker's unchanged write: the page retires it
    _, result = run_ns(leg)
    assert [leg.state(u) for u in ("u1", "u2", "u3", "u4", "u5")] == [
        "removed",
        "removed",
        "removed",
        "cancelled",
        "removed",
    ]
    assert [c["uris"] for c in leg.privacy] == [["u3"]] and leg.deletes == [["u5"]]
    assert (result.released, result.cancelled) == (4, 1)
    # One write was handed facts: the one of the records marked removed by the record alone.
    (facts,) = leg.handed
    assert sorted(facts) == ["u1", "u3"]
    assert (facts["u1"].version, facts["u1"].deleted) == (OLDER, True)
    assert (facts["u3"].version, facts["u3"].deleted) == (OLDER, False)


def _unread_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    """`document_state.head_facts` raises `Unread`."""

    async def unread(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        raise Unread

    monkeypatch.setattr(hold_release.document_state, "head_facts", unread)


# Fails when a head read that fails is taken as no head, or the facts read a cancel
# sends that fails as no row: the release raises the read's error and closes no record.
@pytest.mark.parametrize(
    ("closes", "unread"),
    [("removed", "heads"), ("cancelled", "heads"), ("cancelled", "facts")],
    ids=["removed", "cancelled", "cancelled, its facts read fails"],
)
def test_a_release_raises_the_error_of_a_head_read_that_fails(
    leg: Leg, monkeypatch: pytest.MonkeyPatch, closes: str, unread: str
) -> None:
    monkeypatch.setattr(hold_release.pg, "enabled", lambda: True)
    _removing(monkeypatch)
    if unread == "heads":
        _unread_heads(monkeypatch)
    else:
        _unread_facts(monkeypatch)
        _head_read(monkeypatch, None, (ORG, NS))  # no head above a row: only the facts read fails
    if closes == "removed":
        leg.add(record("u1", "optout"))
    else:
        leg.add(record("u1", "copy_expired", change_id=hold_release.QUEUE))
    with pytest.raises(Unread):
        run_ns(leg)
    assert leg.state("u1") == "deferred"


MIRROR = "acl-" + "a" * 24


@pytest.mark.parametrize("kind", ["gdrive", "slack"])
def test_a_mirrors_revocation_deferral_is_judged_by_its_registry_row(
    leg: Leg, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Fails when a mirror's deferral of cause `credential_revoked` is judged with no row,
    which removes the copy of a worker source that read its upstream again since, and of
    a Slack source whose token clock stopped, which its own evaluator keeps; or when a
    record of another cause there is judged by the namespace's row. The Slack source is a
    member-access one, handed over naming the mirror, whose token clock its namespace's
    row still holds."""
    from server.knowledge.domain.sources import MIRRORED_ACCESS

    again = DEFERRED_AT + timedelta(hours=1)
    worker = {"credential_mode": "worker", "worker_subject": "agent:w"}
    leg.sources["drive"] = KnowledgeSource(
        ORG,
        NS,
        "drive",
        kind,
        "s-1",
        created_at=DEFERRED_AT - timedelta(days=30),
        **({"access": MIRRORED_ACCESS} if kind == "slack" else worker),
    )
    detail = {"status": "ok", "verified_at": again.isoformat()} if kind == "gdrive" else {}

    async def states(org: str, ns: str, sources: dict[str, str]) -> dict[str, Any]:
        assert ns == NS
        assert kind != "slack" or sources == {"drive": "s-1"}  # the namespace's row, by name
        return {n: {"state_value": "", "detail": json.dumps(detail)} for n in sources}

    monkeypatch.setattr(hold_release.sources_store, "read_states", states)
    leg.owners[MIRROR] = NS
    revoked, opted = record("u1#s-1", "credential_revoked"), record("u2#s-1", "optout")
    leg.add(revoked, opted, ns=MIRROR)
    leg.head("u1#s-1")
    _, result = run_ns(leg, ns=MIRROR)
    assert leg.state("u1#s-1", ns=MIRROR) == "cancelled" and result.cancelled == 1
    # No evaluator answers an opt-out with no row: kept, never judged by the row.
    assert leg.state("u2#s-1", ns=MIRROR) == "deferred" and result.kept == 1
    assert sorted(leg.source_namespaces) == sorted([NS, MIRROR])


SLACK_URI = "slack://T0123ABCD/C0123ABCD/1764590000.000100"


@pytest.mark.parametrize(
    ("read_from", "state"),
    [
        ("2026-11-30T00:00:00+00:00", "removed"),  # still private: consent first
        ("2026-12-01T09:00:00+00:00", "cancelled"),  # read again after it turned private
    ],
)
def test_a_released_slack_channel_change_is_removed_unless_the_channel_was_read_again(
    leg: Leg, monkeypatch: pytest.MonkeyPatch, read_from: str, state: str
) -> None:
    stopped_at = "2026-12-01T06:00:00+00:00"
    item = {"type": "channel", "id": "C0123ABCD", "read_from": read_from}
    leg.sources["eng-slack"] = KnowledgeSource(ORG, NS, "eng-slack", "slack", "id-1", items=[item])
    status = "channel_private" if state == "removed" else "ok"
    entry = {"read_from": read_from, "status": status, "stopped_at": stopped_at}
    detail = json.dumps({"slack_channels": {"C0123ABCD": entry}})

    async def _states(org: str, ns: str, sources: dict[str, str]) -> dict[str, Any]:
        return {"eng-slack": {"state_value": "", "detail": detail}}

    monkeypatch.setattr(slack_release.sources_store, "read_states", _states)
    leg.add(record(SLACK_URI, "channel_change", source="eng-slack"))
    leg.head(SLACK_URI, "eng-slack")
    _, result = run_ns(leg)
    assert leg.state(SLACK_URI) == state
    if state == "removed":
        assert [c["uris"] for c in leg.privacy] == [[SLACK_URI]] and result.released == 1
    else:
        assert leg.privacy == [] and SLACK_URI in leg.heads and result.cancelled == 1


@pytest.mark.parametrize(
    ("rule", "controls_read", "named", "state"),
    [
        ("leaves_it_out", True, True, "removed"),
        ("keeps_its_channel", True, True, "cancelled"),
        ("keeps_its_channel_name", True, True, "cancelled"),
        ("misses_its_channel_name", True, True, "removed"),
        # No channel map in the source's own state: no name is known, so none is judged.
        ("keeps_its_channel_name", True, False, "deferred"),
        ("leaves_it_out", False, True, "deferred"),  # the rule unread: kept deferred
    ],
)
def test_a_mirrors_bot_thread_deferral_is_judged_by_its_registry_row_s_rule(
    leg: Leg,
    monkeypatch: pytest.MonkeyPatch,
    rule: str,
    controls_read: bool,
    named: bool,
    state: str,
) -> None:
    """Fails when a member-access chat source's deferred bot-thread removal, recorded in
    the mirror that holds its copies, is judged with no row (no evaluator answers, so the
    copy stays deferred though the rule still leaves it out), or when its channel names
    are read from the namespace's row, which holds none for such a source, so a copy the
    rule keeps by its channel's name is removed for privacy. Judged by the row of the
    namespace the mirror serves, with the names of the source's own state under the
    mirror and its id, the copy goes while the rule leaves it out, is cancelled once the
    rule keeps its channel by id or by name, and stays deferred while the rule, or a
    channel map its prefixes need, cannot be read."""
    from server.knowledge.domain import slack as slack_domain
    from server.knowledge.domain.source_controls import BotThreads, Controls, ControlsUnreadable
    from server.knowledge.domain.sources import MIRRORED_ACCESS

    rules = {
        "leaves_it_out": BotThreads(True),
        "keeps_its_channel": BotThreads(True, keep_channels=("C0123ABCD",)),
        "keeps_its_channel_name": BotThreads(True, keep_channel_prefixes=("alerts-",)),
        "misses_its_channel_name": BotThreads(True, keep_channel_prefixes=("ops-",)),
    }

    async def controls_of(src: KnowledgeSource) -> Controls:
        assert src.namespace == NS
        if not controls_read:
            raise ControlsUnreadable("down")
        return Controls(src.source_id, bot_threads=rules[rule])

    async def fleet(migration: int) -> bool:
        return True

    # The source's own state is under the mirror and its id; the namespace's row holds
    # only its request, status and times.
    entries = {"C0123ABCD": {"name": "alerts-db-1", "status": "ok"}}
    stored = {
        (MIRROR, "s-1"): {"slack_channels": entries} if named else {"full_at": "x"},
        (NS, "eng-slack"): {"last_status": "ok"},
    }
    asked: list[tuple[str, dict[str, str]]] = []

    async def states(org: str, ns: str, sources: dict[str, str]) -> dict[str, Any]:
        asked.append((ns, dict(sources)))
        return {
            k: {"state_value": "", "detail": json.dumps(stored[(ns, k)])}
            for k in sources
            if (ns, k) in stored
        }

    monkeypatch.setattr(slack_release.source_controls, "controls_of", controls_of)
    monkeypatch.setattr(slack_release, "fleet_at_cached", fleet)
    monkeypatch.setattr(slack_release.sources_store, "read_states", states)
    leg.sources["eng-slack"] = KnowledgeSource(
        ORG, NS, "eng-slack", "slack", "s-1", access=MIRRORED_ACCESS
    )
    leg.owners[MIRROR] = NS
    uri = f"{SLACK_URI}#{'0' * 8}-0000-4000-8000-{'0' * 12}"
    mark = slack_domain.BOT_THREAD_MARK
    leg.add(record(uri, "excluded_author", source="eng-slack", rule_id=mark), ns=MIRROR)
    leg.head(uri, "eng-slack")
    run_ns(leg, ns=MIRROR)
    assert leg.state(uri, ns=MIRROR) == state
    assert [c["uris"] for c in leg.privacy] == ([[uri]] if state == "removed" else [])
    assert MIRROR not in leg.source_namespaces
    prefixed = controls_read and rules[rule].keep_channel_prefixes
    assert set(map(str, asked)) == ({str((MIRROR, {"s-1": "s-1"}))} if prefixed else set())


@pytest.mark.parametrize("cleared", [False, True], ids=["reaction-set", "reaction-cleared"])
def test_a_held_opt_out_removal_still_runs_once_its_source_was_removed(
    leg: Leg, monkeypatch: pytest.MonkeyPatch, cleared: bool
) -> None:
    """Fails when removing a Slack source without deleting its documents (its row left
    inactive) lets an opted-out thread a hold kept stay readable after the hold ends,
    whether or not the reaction was cleared first."""
    from server.knowledge.domain.source_controls import Controls

    reads: list[str] = []

    async def controls_of(src: KnowledgeSource) -> Controls:
        reads.append(src.name)
        return Controls(src.source_id, optout_reaction="" if cleared else "no_entry_sign")

    monkeypatch.setattr(slack_release.source_controls, "controls_of", controls_of)
    item = {"type": "channel", "id": "C0123ABCD", "read_from": "2026-11-30T00:00:00+00:00"}
    src = KnowledgeSource(ORG, NS, "eng-slack", "slack", "id-1", items=[item])
    leg.sources["eng-slack"] = replace(src, active=False)  # what knowledge.source.remove leaves
    leg.add(record(SLACK_URI, "optout", source="eng-slack"))
    leg.head(SLACK_URI, "eng-slack")
    _, result = run_ns(leg)
    assert leg.state(SLACK_URI) == "removed" and result.released == 1
    (call,) = leg.privacy
    assert (call["uris"], call["cause"]) == ([SLACK_URI], "optout")
    assert reads == []  # an inactive source removes: its controls decide nothing


def test_a_short_page_wraps_round_to_the_first_key(leg: Leg) -> None:
    leg.add(record("u1"))
    run_ns(leg, start="8" * 64)
    assert [(a, u) for a, u, _ in leg.reads] == [(("8" * 64, ""), "g"), (("", ""), "8" * 64)]
    assert leg.param_reads == [(NS,)]  # the hold parameters, read once for both pages


def test_unread_holds_run_nothing(leg: Leg) -> None:
    leg.add(record("u1"))
    leg.head("u1")
    leg.unreadable.add((ORG, NS))
    result = _run_pass(leg)
    assert result.held_unreadable == 1 and leg.state("u1") == "deferred"
    assert not result.behind


def test_free_deferred_reads_only_what_no_hold_covers() -> None:
    from server.knowledge.store import document_removals as real

    seen: list[tuple[str, dict[str, Any]]] = []

    class Client:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
            seen.append((sql, params))
            return []

    holds = held_params(ORG, [NS], owners={})
    asyncio.run(
        real.free_deferred(ORG, NS, holds=holds, after=("a", "b"), upto="g", limit=5, ch=Client())
    )
    ((sql, params),) = seen
    assert "NOT ((namespace, source_uri) IN" in sql and "address_sha256 < {upto:String}" in sql
    assert params["held_ns"] == [NS] and params["upto"] == "g"


# ---- the pass ----


@dataclass
class Ran:
    result: hold_release.LegResult
    cursor: str

    def __getattr__(self, name: str) -> Any:
        return getattr(self.result, name)


def _run_pass(w: Leg, cursor: str = "", *, stop_at: float | None = 1e18) -> Any:
    ctx = pass_context.begin(hold_release.WORKER, resume_cursor=cursor)
    try:
        return Ran(asyncio.run(hold_release.run_pass(stop_at=stop_at)), ctx.cursor)
    finally:
        pass_context.clear()


def test_a_namespace_drains_in_passes_of_a_thousand(leg: Leg) -> None:
    for n in range(2500):
        leg.add(record(f"u{n:04}"))
        leg.head(f"u{n:04}")
    done = []
    cursor = ""
    for _ in range(4):
        r = _run_pass(leg, cursor)
        cursor = r.cursor
        done.append((r.released, r.behind))
    assert done == [(1000, True), (1000, True), (500, True), (0, False)]


def test_records_every_evaluator_keeps_never_make_a_pass_behind(leg: Leg) -> None:
    for n in range(1000):
        leg.add(record(f"u{n:04}", "optout"))
    r = _run_pass(leg)
    assert r.kept == 1000 and not r.behind


@pytest.mark.parametrize(("deadline", "walked"), [(100.0, 3), (200.0, 6)])
def test_with_no_stop_at_the_pass_stops_at_80_percent_of_its_deadline(
    leg: Leg, monkeypatch: pytest.MonkeyPatch, deadline: float, walked: int
) -> None:
    from server.workers import registry

    for _org, ns in _keys(10):
        leg.add(record(f"{ns}-u", "optout"), ns=ns)
    asked: list[str] = []

    def deadline_of(worker: str) -> float:
        asked.append(worker)
        return deadline

    monkeypatch.setattr(registry, "pass_deadline_seconds", deadline_of)
    clock = [1000.0]
    monkeypatch.setattr(hold_release.time, "monotonic", lambda: clock[0])
    real = hold_release._walk_key

    async def slow(key: Any, **kw: Any) -> Any:
        clock[0] += 30.0  # each namespace takes 30 s
        return await real(key, **kw)

    monkeypatch.setattr(hold_release, "_walk_key", slow)
    pass_context.begin(hold_release.WORKER)
    try:
        result = asyncio.run(hold_release.run_pass())
    finally:
        pass_context.clear()
    # stop_at = 1000 + 0.8 * deadline: namespaces start at 1000, 1030, ... while below it.
    assert asked == [hold_release.WORKER] and result.namespaces == walked


def test_a_random_start_reaches_the_runnable_records_behind_a_full_page(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded = random.Random(7)
    monkeypatch.setattr(
        hold_release.secrets, "token_hex", lambda n: f"{seeded.getrandbits(8 * n):0{2 * n}x}"
    )
    for n in range(1500):
        leg.add(record(f"kept{n:04}", "optout"))  # no evaluator: never runs
    runnable = [f"run{n}" for n in range(10)]
    for u in runnable:
        leg.add(record(u))
        leg.head(u)
    cursor, passes = "", 0
    while any(leg.state(u) == "deferred" for u in runnable):
        passes += 1
        assert passes <= 8, "the random start never reached every runnable record"
        r = _run_pass(leg, cursor)
        cursor = r.cursor
        assert r.kept + r.released == 1000  # each page full
    assert all(leg.state(u) == "removed" for u in runnable)


def test_no_namespace_starts_past_stop_at(leg: Leg) -> None:
    leg.add(record("u1"))
    leg.head("u1")
    r = _run_pass(leg, stop_at=0.0)
    assert r.namespaces == 0 and leg.state("u1") == "deferred"


def test_scrubbed_holds_lose_their_older_versions(leg: Leg) -> None:
    leg.scrubbed = [(ORG, NS, 1, 30), (ORG, NS, 2, 31), (ORG, "ops", 1, 9)]
    r = _run_pass(leg)
    assert leg.scrub_deletes == [(ORG, NS, {1: 30, 2: 31}), (ORG, "ops", {1: 9})]
    assert r.holds_scrubbed == 6


def test_a_failing_scrub_still_walks_the_namespaces(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted = _noting(monkeypatch)
    leg.scrubbed = [(ORG, "aaa", 1, 30), (ORG, "bbb", 1, 9)]  # in scrubbed_with_older's order
    leg.scrub_fails = {"aaa"}
    leg.add(record("u1"))
    leg.head("u1")
    r = _run_pass(leg)
    assert leg.scrub_deletes == [(ORG, "bbb", {1: 9})] and r.holds_scrubbed == 2
    assert noted == ["legal hold scrub"] and r.released == 1


def _noting(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    noted: list[str] = []
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": noted.append(what))
    return noted


# ---- the record of the holds ----


async def _past_batches() -> frozenset[str]:
    return frozenset()


def _levelling(
    leg: Leg, monkeypatch: pytest.MonkeyPatch, *, postgres: bool, fails: bool = False
) -> list[Any]:
    """The pass's steps in the order they ran: each levelling of the record with what it
    was called with, the read of the scrubbed holds, and each namespace's first read."""
    ran: list[Any] = []
    client = object()

    async def record_behind(ch: Any, past_batches: Any, *, apply: bool, named: Any) -> Any:
        ran.append(("level", ch is client, past_batches, apply, named))
        if fails:
            raise ConnectionError("postgres unreachable")
        return legal_holds_boot.Brought(0, [])

    async def scrubbed_with_older(limit: int) -> list[tuple[str, str, int, int]]:
        ran.append("scrubs")
        return []

    async def held_set(org: str, ns: str) -> HeldSet:
        ran.append("namespace")
        return HeldSet({}, {})

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(hold_release, "get_client", lambda: client)
    monkeypatch.setattr(hold_release, "_past_batches", _past_batches)
    monkeypatch.setattr(legal_holds_boot, "record_behind", record_behind)
    monkeypatch.setattr(hold_release.holds_store, "scrubbed_with_older", scrubbed_with_older)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    leg.add(record("u1"))
    leg.head("u1")
    return ran


def test_a_pass_under_the_postgres_authority_levels_the_hold_record_once_and_first(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass leaves a hold write whose record write failed unrecorded, levels
    without writing, levels over another reader than the one wired, levels after its work
    on the namespaces, or hands the levelling another set of the holds it has named than
    the process's one, so a hold it cannot record is named again on every pass."""
    ran = _levelling(leg, monkeypatch, postgres=True)
    r = _run_pass(leg)
    assert ran == [("level", True, _past_batches, True, ran[0][4]), "scrubs", "namespace"]
    assert ran[0][4] is hold_release._unrecordable_named
    assert r.released == 1


def test_a_levelling_that_fails_is_noted_and_the_pass_goes_on(
    leg: Leg, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    noted = _noting(monkeypatch)
    ran = _levelling(leg, monkeypatch, postgres=True, fails=True)
    with caplog.at_level(logging.WARNING, logger=hold_release.__name__):
        r = _run_pass(leg)
    assert [step if isinstance(step, str) else step[0] for step in ran] == [
        "level",
        "scrubs",
        "namespace",
    ]
    assert noted == ["legal hold record"] and r.released == 1
    assert [rec.getMessage() for rec in caplog.records] == [
        "knowledge_source_governance: levelling the legal hold record failed: ConnectionError"
    ]


def test_a_pass_with_no_reader_wired_notes_it_and_goes_on(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted = _noting(monkeypatch)
    ran = _levelling(leg, monkeypatch, postgres=True)
    monkeypatch.setattr(hold_release, "_past_batches", None)
    r = _run_pass(leg)
    assert ran == ["scrubs", "namespace"]  # nothing is recorded over an unread deletion ledger
    assert noted == ["legal hold record"] and r.released == 1


def test_a_pass_under_the_clickhouse_authority_levels_nothing(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = _levelling(leg, monkeypatch, postgres=False)
    assert _run_pass(leg).released == 1
    assert ran == ["scrubs", "namespace"]


def test_the_wiring_hands_the_leg_the_deletion_ledgers_reader() -> None:
    """Fails when the leg levels over another reader than the deletion ledger's: a row
    recorded for an org past its batches outlives the org's deletion. The session's
    fixture has run `wire()` (tests/conftest.py)."""
    assert hold_release._past_batches is org_deletions.past_batches


def test_a_busy_namespace_waits_and_the_others_are_released(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted = _noting(monkeypatch)
    a, b = sorted(["ns-a", "ns-b"], key=lambda ns: hold_release.digest((ORG, ns)))
    for ns in (a, b):
        leg.add(record(f"{ns}-u"), ns=ns)
        leg.head(f"{ns}-u")
    leg.busy = {a}  # walked first: a sync turn holds one of its documents
    r = _run_pass(leg)
    assert leg.state(f"{a}-u", ns=a) == "deferred" and leg.state(f"{b}-u", ns=b) == "removed"
    assert r.released == 1 and r.namespaces == 2 and noted == []  # a refusal, not a failure
    c = hold_release.parse_cursor(r.cursor)
    assert c.since == 0 and not c.dirty  # the round closed dirty: `since` stays
    # Next pass the busy namespace is changed still, and runs once its document is free.
    leg.busy = set()
    assert _run_pass(leg, r.cursor).released == 1 and leg.state(f"{a}-u", ns=a) == "removed"


@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("down"),
        OverloadedError("pool busy", retry_after_s=1),
        HeadMoved("doc://made-up/one"),
    ],
    # An overload other than `source_busy` is a failure, and so is a release refused
    # over a head above the row it read.
    ids=["down", "overloaded", "head moved"],
)
def test_a_failing_namespace_is_noted_and_the_others_are_released(
    leg: Leg, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    noted = _noting(monkeypatch)
    a, b = sorted(["ns-a", "ns-b"], key=lambda ns: hold_release.digest((ORG, ns)))
    for ns in (a, b):
        leg.add(record(f"{ns}-u"), ns=ns)
        leg.head(f"{ns}-u")
    leg.broken = {a: error}
    r = _run_pass(leg)
    assert leg.state(f"{a}-u", ns=a) == "deferred" and leg.state(f"{b}-u", ns=b) == "removed"
    assert noted == ["release leg namespace"] and r.held_unreadable == 0
    assert hold_release.parse_cursor(r.cursor).since == 0


def test_a_page_reads_its_registry_rows_at_sequential_consistency_as_decision_statements_and_writes_outside_both_scopes(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read of the namespace a mirror serves or of a group's source row
    enters one of `ch.sequential_reads()` and `ch.decision_reads()` alone or neither, when
    the group's evaluator runs outside `ch.decision_reads()` or inside the leg's
    `ch.sequential_reads()`, or when a record is written inside either."""
    scopes: dict[str, tuple[bool, bool]] = {}

    def noting(what: str, fn: Any) -> Any:
        async def call(*args: Any, **kw: Any) -> Any:
            scopes[what] = (ch.sequential_reads_active(), ch.decision_reads_var.get())
            return await fn(*args, **kw)

        return call

    async def cancels(src: Any, recs: Sequence[Removal]) -> dict[str, Any]:
        return {r.removal_id: "cancel" for r in recs}

    monkeypatch.setattr(
        hold_release.mirrors_store, "owners_of", noting("mirror namespace", leg.owners_of)
    )
    monkeypatch.setattr(
        hold_release.sources_store, "latest_source", noting("source row", leg.latest_source)
    )
    monkeypatch.setattr(document_removals, "set_state", noting("write", leg.set_state))
    monkeypatch.setattr(
        hold_release, "evaluator_for", lambda src, cause: noting("evaluator", cancels)
    )
    leg.owners[MIRROR] = NS
    leg.add(record("u1#s-1", "credential_revoked"), ns=MIRROR)
    _, result = run_ns(leg, ns=MIRROR)
    assert scopes == {
        "mirror namespace": (True, True),
        "source row": (True, True),
        "evaluator": (False, True),
        "write": (False, False),
    }
    assert leg.state("u1#s-1", ns=MIRROR) == "cancelled" and result.cancelled == 1


def test_a_page_whose_source_row_cannot_be_read_closes_no_record_and_is_noted(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source row that cannot be read when the page's groups are judged closes no record
    of its page: the error leaves the page before any write, the pass notes it, and the
    next namespace is released. Fails when the failed read is answered as no row."""
    noted = _noting(monkeypatch)
    a, b = sorted(["ns-a", "ns-b"], key=lambda ns: hold_release.digest((ORG, ns)))
    leg.add(record(f"{a}-u"), record(f"{a}-r", "retention", source="plans"), ns=a)
    leg.add(record(f"{b}-u"), ns=b)
    for ns in (a, b):
        leg.head(f"{ns}-u")

    async def unread_plans(org: str, ns: str, name: str) -> Any:
        if name == "plans":
            raise ConnectionError("down")
        return await leg.latest_source(org, ns, name)

    monkeypatch.setattr(hold_release.sources_store, "latest_source", unread_plans)
    r = _run_pass(leg)
    assert leg.state(f"{a}-u", ns=a) == "deferred" and leg.state(f"{a}-r", ns=a) == "deferred"
    assert leg.state(f"{b}-u", ns=b) == "removed"
    assert noted == ["release leg namespace"] and (r.released, r.cancelled) == (1, 0)
    assert leg.deletes == [[f"{b}-u"]] and leg.privacy == []


# ---- the erasures waiting on released holds ----


def _waits(monkeypatch: pytest.MonkeyPatch, answer: Any) -> list[str]:
    """`hold_waits.run_released` answers `answer` (a `Released`, or an exception it
    raises); the namespaces it ran."""
    from server.erasure.app import hold_waits

    ran: list[str] = []

    async def run_released(_org: str, ns: str, *, stop_at: float | None = None) -> Any:
        ran.append(ns)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(hold_waits, "run_released", run_released)
    return ran


def _walk(*, waits: bool = True) -> tuple[bool | None, hold_release.LegResult]:
    result = hold_release.LegResult()
    out = asyncio.run(
        hold_release._walk_key((ORG, NS), pass_id="p_test", result=result, waits=waits)
    )
    return out, result


def _released(finished: int, left: bool) -> Any:
    from server.erasure.app.hold_waits import Released

    return Released(finished=finished, left=left, causes={})


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (_released(0, False), False),
        (_released(2, False), True),
        # Progress with free waits left: the pass is behind, and the round stays dirty.
        (_released(1, True), True),
        # Free waits not run before the deadline, a runner's failure or residue left: the
        # round stays dirty, so the namespace is walked again next round.
        (_released(0, True), None),
        (ConnectionError("down"), None),
    ],
    ids=["none", "finished", "finished-and-left", "left", "failed"],
)
def test_a_namespaces_waits_say_whether_it_finished(
    leg: Leg, monkeypatch: pytest.MonkeyPatch, answer: Any, expected: bool | None
) -> None:
    _noting(monkeypatch)
    _waits(monkeypatch, answer)
    out, result = _walk()
    assert out is expected
    assert result.erasures_finished == getattr(answer, "finished", 0)


def test_failing_deferred_records_still_finish_the_waits(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted = _noting(monkeypatch)
    ran = _waits(monkeypatch, _released(1, False))
    leg.add(record("u"))
    leg.head("u")
    leg.broken = {NS: ConnectionError("down")}
    out, result = _walk()
    assert ran == [NS] and result.erasures_finished == 1
    # A wait finished: progress, so the pass is behind and the round stays dirty.
    assert out is True and noted == ["release leg namespace"]


def test_unread_holds_run_neither_the_records_nor_the_waits(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = _waits(monkeypatch, _released(1, False))
    leg.unreadable = {(ORG, NS)}
    out, result = _walk()
    assert out is None and ran == [] and result.held_unreadable == 1


def test_a_release_that_finishes_part_of_its_waits_is_behind_and_keeps_the_round_dirty(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A large release finishes one slice of its waits a pass: the next pass comes at the
    behind interval, and `since` stays until a round finds the namespace finished."""
    from server.erasure.app import hold_waits

    async def waiting_versions() -> dict[tuple[str, str], int]:
        return {(ORG, NS): 1}

    monkeypatch.setattr(hold_waits, "waiting_versions", waiting_versions)
    _waits(monkeypatch, _released(1, True))
    r = _run_pass(leg)
    c = hold_release.parse_cursor(r.cursor)
    assert r.erasures_finished == 1 and r.behind
    assert c.since == 0 and c.round == 0  # the round closed dirty: `since` stays
    _waits(monkeypatch, _released(0, False))
    r = _run_pass(leg, r.cursor)
    assert not r.behind and hold_release.parse_cursor(r.cursor).since > 0


# ---- the cursor ----


def _keys(n: int, prefix: str = "ns") -> list[tuple[str, str]]:
    return [(ORG, f"{prefix}{i:03}") for i in range(n)]


def test_the_cursor_reads_back_and_fits() -> None:
    c = hold_release.Cursor(
        since=1_765_000_000_000_000_000,
        round=1_765_000_100_000_000_000,
        cafter=hold_release.digest(("o" * 64, "n" * 128)),
        dirty=True,
        after="0123456789abcdef",
        hot="fedcba9876543210",
    )
    assert len(c.text()) <= 94 and hold_release.parse_cursor(c.text()) == c
    assert hold_release.parse_cursor("nonsense") == hold_release.Cursor()
    assert hold_release.parse_cursor("1:2:zz:0::") == hold_release.Cursor()


def test_changed_keys_go_forty_a_pass_beside_ten_rest_slots() -> None:
    changed, rest = _keys(60, "c"), _keys(30, "r")
    versions = {k: 10**20 for k in changed}
    cursor = hold_release.Cursor(since=10**19)  # the rest's versions are older
    walk, _ = hold_release.plan_walk(changed + rest, versions, cursor, 5)
    assert len(walk.changed) == 40 and len(walk.rest) == 10 and walk.pending_left
    cursor.cafter = hold_release.digest(walk.changed[-1])
    walk2, _ = hold_release.plan_walk(changed + rest, versions, cursor, 6)
    assert len(walk2.changed) == 20 and len(walk2.rest) == 30 and not walk2.pending_left
    assert set(walk.changed) | set(walk2.changed) == set(changed)


def test_changed_keys_alone_go_fifty_then_ten() -> None:
    keys = _keys(60)
    walk, _ = hold_release.plan_walk(keys, dict.fromkeys(keys, 10**20), hold_release.Cursor(), 5)
    assert len(walk.changed) == 50 and walk.pending_left


def test_a_round_over_finished_keys_moves_since(leg: Leg) -> None:
    for _org, ns in _keys(3):
        leg.add(record(f"{ns}-u", "optout"), ns=ns)  # kept: nothing more can run
    leg.versions = dict.fromkeys(_keys(3), 10**20)
    first = _run_pass(leg)
    c = hold_release.parse_cursor(first.cursor)
    assert c.round == 0 and c.since > 0 and not c.dirty  # every key finished in the round


def test_an_unfinished_key_keeps_since(leg: Leg) -> None:
    leg.add(record("u1"))
    leg.head("u1")
    leg.versions = {(ORG, NS): 10**20}
    c = hold_release.parse_cursor(_run_pass(leg).cursor)
    assert c.since == 0 and c.round == 0  # progress: the round was dirty


def test_stop_at_resumes_after_the_last_changed_key(leg: Leg) -> None:
    keys = _keys(30)
    for _org, ns in keys:
        leg.add(record(f"{ns}-u", "optout"), ns=ns)
    leg.versions = dict.fromkeys(keys, 10**20)
    calls = {"n": 0}
    real = hold_release._walk_key

    async def counting(key: Any, **kw: Any) -> Any:
        calls["n"] += 1
        return await real(key, **kw)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(hold_release, "_walk_key", counting)
        ticks = iter(range(10**6))
        mp.setattr(hold_release.time, "monotonic", lambda: next(ticks))
        first = _run_pass(leg, stop_at=20.5)
    c = hold_release.parse_cursor(first.cursor)
    order = sorted(keys, key=hold_release.digest)
    assert c.cafter == hold_release.digest(order[calls["n"] - 1]) and first.behind


def _walked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    walked: list[tuple[str, str]] = []
    real = hold_release._walk_key

    async def recording(key: Any, **kw: Any) -> Any:
        walked.append(key)
        return await real(key, **kw)

    monkeypatch.setattr(hold_release, "_walk_key", recording)
    return walked


def _kept_in(leg: Leg, keys: Sequence[tuple[str, str]], version: int | None = None) -> None:
    """One record no evaluator runs in each key: every walk of it finishes it."""
    for org, ns in keys:
        leg.add(record(f"{ns}-u", "optout"), org=org, ns=ns)
        if version is not None:
            leg.versions[(org, ns)] = version


def test_the_catalogue_index_lane_leaves_the_release_legs_cursor_as_it_wrote_it(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the catalogue leg's index lane, which runs after the release leg in the
    same pass and shares its cursor, writes that cursor when it runs out of time: the next
    pass's release leg would read a cursor it cannot parse and open a fresh round, so a
    round longer than one pass never closes."""
    from server.knowledge.app import catalog_leg, catalog_section
    from server.knowledge.app.source_governance import PassReads
    from server.knowledge.store import catalog as catalog_store
    from server.knowledge.store import sources as source_store

    refreshed: list[str] = []

    async def indexed_namespaces() -> dict[tuple[str, str], catalog_store.IndexMarker]:
        # Due whatever the clock: their last refreshes did not finish.
        marker = catalog_store.IndexMarker(DEFERRED_AT, complete=False)
        return dict.fromkeys([(ORG, "a"), (ORG, "b")], marker)

    async def all_active_sources() -> list[KnowledgeSource]:
        return []

    async def inactive_namespaces(pairs: Any) -> set[tuple[str, str]]:
        return set()

    async def refresh_index(org: str, namespace: str, *, stop_at: float, retired: bool) -> bool:
        refreshed.append(namespace)
        return True

    monkeypatch.setattr(catalog_store, "indexed_namespaces", indexed_namespaces)
    monkeypatch.setattr(source_store, "all_active_sources", all_active_sources)
    monkeypatch.setattr(source_store, "inactive_namespaces", inactive_namespaces)
    monkeypatch.setattr(catalog_section, "refresh_index", refresh_index)
    _kept_in(leg, _keys(60), 10**20)  # 60 changed keys: a round of two passes

    def one_pass(cursor: str) -> str:
        """The cursor the supervisor keeps after a pass that runs the release leg, then an
        index lane out of time before its first namespace."""
        ctx = pass_context.begin(hold_release.WORKER, resume_cursor=cursor)
        try:
            asyncio.run(hold_release.run_pass(stop_at=1e18))
            released = ctx.cursor
            tally = catalog_leg.Tally()
            asyncio.run(catalog_leg.index_lane(PassReads(), [], stop_at=0.0, tally=tally))
        finally:
            pass_context.clear()
        assert tally.behind and refreshed == [] and ctx.cursor == released
        return ctx.cursor or cursor

    first = one_pass("")
    opened = hold_release.parse_cursor(first).round
    assert opened != 0  # 50 of the 60 walked: the round stays open
    closed = hold_release.parse_cursor(one_pass(first))
    assert closed.round == 0 and closed.since == opened  # the same round closed


def test_an_empty_cursor_walks_120_keys_50_50_20_then_moves_since(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = _keys(120)
    _kept_in(leg, keys)  # versions 1: changed only under an empty cursor
    walked = _walked(monkeypatch)
    cursor, per_pass, opened = "", [], 0
    for n in range(3):
        r = _run_pass(leg, cursor)
        cursor = r.cursor
        c = hold_release.parse_cursor(cursor)
        opened = opened or c.round
        per_pass.append(r.namespaces)
        assert r.behind == (n < 2)  # unwalked changed keys, never kept records
    assert per_pass == [50, 50, 20] and sorted(walked) == sorted(keys)
    c = hold_release.parse_cursor(cursor)
    assert c.since == opened and c.round == 0 and not c.dirty  # the first pass's start


def test_60_changed_keys_with_nothing_runnable_are_behind_once(leg: Leg) -> None:
    changed, rest = _keys(60, "c"), _keys(10, "r")
    _kept_in(leg, changed, 10**20)
    _kept_in(leg, rest, 1)
    since = hold_release.Cursor(since=10**19).text()  # the rest's versions are older
    first = _run_pass(leg, since)
    assert first.namespaces == 50 and first.behind  # 40 changed beside 10 rest; 20 pending
    second = _run_pass(leg, first.cursor)
    assert second.namespaces == 30 and not second.behind  # the 20 left, the round closes
    assert hold_release.parse_cursor(second.cursor).round == 0


def test_a_release_mid_round_is_walked_this_round_above_cafter_else_next(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    busy, quiet = _keys(60, "c"), _keys(100, "q")
    _kept_in(leg, busy, 10**18)  # changed since 10**17, unchanged once `since` moves on
    _kept_in(leg, quiet, 1)
    walked = _walked(monkeypatch)
    first = _run_pass(leg, hold_release.Cursor(since=10**17).text())
    c = hold_release.parse_cursor(first.cursor)
    assert first.behind and c.round and c.cafter  # the round is open, 20 changed pending
    # The rest the next pass reaches (at most 30): neither released key may be among them.
    others = sorted(quiet, key=hold_release.digest)
    rotation = [k for k in others if hold_release.digest(k) > c.after] + [
        k for k in others if hold_release.digest(k) <= c.after
    ]
    late = rotation[30:]
    above = next(k for k in late if hold_release.digest(k) > c.cafter)
    below = next(k for k in late if hold_release.digest(k) < c.cafter)
    leg.versions[above] = leg.versions[below] = 10**20  # their holds were released
    walked.clear()
    second = _run_pass(leg, first.cursor)
    assert above in walked and below not in walked
    assert hold_release.parse_cursor(second.cursor).round == 0  # the round closed
    walked.clear()
    _run_pass(leg, second.cursor)
    assert below in walked  # the next round's changed keys


def test_the_cursor_fits_after_every_namespace_of_a_pass(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = "o" * 64
    keys = [(org, f"{n:03}" + "n" * 125) for n in range(12)]
    _kept_in(leg, keys[:6], 10**20)
    for org_, ns in keys[6:]:
        leg.add(record(f"{ns}-u"), org=org_, ns=ns)
        leg.head(f"{ns}-u")
    written: list[str] = []
    real = pass_context.set_cursor

    def keep(value: str) -> None:
        written.append(value)
        real(value)

    monkeypatch.setattr(pass_context, "set_cursor", keep)
    cursor = hold_release.Cursor(since=10**19 - 1).text()  # 19 digits, as an epoch in ns
    walks = 0
    for _ in range(3):
        r = _run_pass(leg, cursor)
        cursor, walks = r.cursor, walks + r.namespaces
    assert walks > len(keys) and len(written) > walks  # once a namespace, once a pass
    for text in written:
        assert len(text) <= 94 and hold_release.parse_cursor(text).text() == text


def test_an_unfinished_unchanged_key_is_walked_first_next_pass() -> None:
    keys = _keys(20)
    hot = sorted(keys, key=hold_release.digest)[7]
    cursor = hold_release.Cursor(since=10**20, hot=hold_release.digest(hot))
    walk, _ = hold_release.plan_walk(keys, {}, cursor, 5)
    # with no changed key the rest takes every other slot
    assert walk.hot == hot and hot not in walk.rest and len(walk.rest) == 19


# ---- the worker ----


@contextlib.contextmanager
def _record(_worker: str) -> Iterator[SimpleNamespace]:
    yield SimpleNamespace(outcome={})


# The deadline each floor leg was given, in the order the passes ran.
floor_stops: list[float] = []


def _sources_leg(
    monkeypatch: pytest.MonkeyPatch,
    tally: Any,
    seen: list[float] | None = None,
    catalog: Any = None,
    shared: list[Any] | None = None,
    optout: Any = None,
    rolling: Any = None,
    revoked: Any = None,
    floor: int | Exception | None = 0,
) -> None:
    """The revocation leg answers `revoked`, the sources leg `tally`, the rolling leg
    `rolling`, the catalogue leg `catalog`, the opt-out leg `optout` (empty tallies by
    default), the floor leg `floor` and the advice leg an empty tally; each leg but the
    floor leg records its stop time in `seen` (the floor leg in `floor_stops`), and the
    sources, rolling and catalogue legs their pass reads in `shared`."""
    purge = source_governance.revocation_purge
    revoked = revoked if revoked is not None else purge.Tally()

    async def revocation_leg(*, stop_at: float) -> Any:
        if seen is not None:
            seen.append(stop_at)
        return revoked

    async def overdue() -> int:
        return 0

    monkeypatch.setattr(purge, "run_leg", revocation_leg)
    monkeypatch.setattr(revocation_queue, "overdue", overdue)

    def leg(answer: Any) -> Any:
        async def run_once(*, stop_at: float, reads: Any, **refresh: float) -> Any:
            if seen is not None:
                seen.extend([*refresh.values(), stop_at])
            if shared is not None:
                shared.append(reads)
            return answer

        return run_once

    monkeypatch.setattr(source_governance.source_governance, "run_once", leg(tally))
    rolling = rolling if rolling is not None else source_governance.rolling_sweep.Tally()
    monkeypatch.setattr(source_governance.rolling_sweep, "run_once", leg(rolling))
    catalog = catalog if catalog is not None else source_governance.catalog_leg.Tally()
    monkeypatch.setattr(source_governance.catalog_leg, "run_once", leg(catalog))
    answer = optout if optout is not None else source_governance.attribution_optout.LegTally()

    async def optout_leg(*, stop_at: float) -> Any:
        if seen is not None:
            seen.append(stop_at)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(source_governance.attribution_optout, "optout_leg", optout_leg)

    async def below_floor_count(*, stop_at: float) -> int | None:
        floor_stops.append(stop_at)
        if isinstance(floor, Exception):
            raise floor
        return floor

    monkeypatch.setattr(source_governance.link_audits, "below_floor_count", below_floor_count)

    async def advice_leg(_reads: Any, *, stop_at: float) -> Any:
        if seen is not None:
            seen.append(stop_at)
        return source_governance.mode_advice.Tally()

    monkeypatch.setattr(source_governance.mode_advice, "run_pass", advice_leg)


def test_the_worker_marks_a_behind_pass_despite_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[float] = []

    async def leg_pass(*, stop_at: float) -> hold_release.LegResult:
        seen.append(stop_at)
        return hold_release.LegResult(released=1000, behind=True)

    catalog = source_governance.catalog_leg.Tally(rewritten=7, pending=2)
    sources = source_governance.source_governance.Tally(removed=3)
    reads: list[Any] = []
    _sources_leg(monkeypatch, sources, seen, catalog, reads)
    monkeypatch.setattr(source_governance.hold_release, "run_pass", leg_pass)
    monkeypatch.setattr(source_governance, "record_pass", _record)
    monkeypatch.setattr(source_governance.time, "monotonic", lambda: 100.0)
    ctx = pass_context.begin(source_governance.WORKER)
    try:
        counts = asyncio.run(source_governance.run_pass())
    finally:
        pass_context.clear()
    # The revocation leg first, then the sources leg, the rolling leg, the release leg,
    # and the catalogue leg over the same pass's reads, its refresh phase stopping at its
    # own share before its retags'; the opt-out leg to the pass's deadline, and the advice
    # leg last, a namespace's reads and write before it.
    assert seen == [
        100.0 + 600.0 * 0.25,
        100.0 + 600.0 * 0.5,
        100.0 + 600.0 * 0.7,
        100.0 + 600.0 * 0.8,
        100.0 + 600.0 * 0.85,
        100.0 + 600.0 * 0.95,
        100.0 + 600.0,
        100.0 + 600.0 - 300.0,
    ]
    sources_reads, rolling_reads, catalog_reads = reads
    assert isinstance(sources_reads, source_governance.source_governance.PassReads)
    assert rolling_reads is sources_reads and catalog_reads is sources_reads
    assert counts["released"] == 1000 and counts["removed"] == 3
    assert counts["tags_rewritten"] == 7
    assert ctx.behind and ctx.behind_despite_failures and not ctx.idle
    assert ctx.public_counts == {
        "revocations_done": 0,
        "revocations_pending": 0,
        "removed": 3,
        "deferred": 0,
        "shortened": 0,
        "candidates_cancelled": 0,
        "sources": 0,
        "blocked": 0,
        "retired_links": 0,
        "rolling_sources": 0,
        "rolling_removed_sources": 0,
        "rolling_purged_unrederived": 0,
        "rolling_expired_retired": 0,
        "rolling_versions_purged": 0,
        "rolling_deferred": 0,
        "rolling_decisions_marked": 0,
        "rolling_decisions_restated": 0,
        "rolling_decisions_held": 0,
        "rolling_overdue": 0,
        "released": 1000,
        "cancelled": 0,
        "held_unreadable": 0,
        "erasures_finished": 0,
        "tags_rewritten": 7,
        "tags_pending": 2,
        "cards_refreshed": 0,
        "cards_probed": 0,
        "index_refreshed": 0,
        "optout_namespaces": 0,
        "optout_rewritten": 0,
        "advice_namespaces": 0,
        "advice_moves": 0,
    }
    spec = worker_spec(source_governance.WORKER)
    assert next_interval_seconds(spec, ctx, partial=True) == 30


def _content_part_pass(
    monkeypatch: pytest.MonkeyPatch, *, holds: Any = None, waits: Any = None
) -> pass_context.PassContext:
    """A pass under the Postgres authority whose other legs find nothing, with the content
    shards' part's two steps as given (`holds`, `waits`; one not given does nothing): the
    pass's context."""

    async def leg_pass(*, stop_at: float) -> hold_release.LegResult:
        return hold_release.LegResult()

    async def nothing(result: Any, stop_at: float) -> None:
        return None

    monkeypatch.setattr(source_governance.content_holds, "release_holds", holds or nothing)
    monkeypatch.setattr(source_governance.content_erasure, "finish_waits", waits or nothing)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    _sources_leg(monkeypatch, source_governance.source_governance.Tally())
    monkeypatch.setattr(source_governance.hold_release, "run_pass", leg_pass)
    monkeypatch.setattr(source_governance, "record_pass", _record)
    ctx = pass_context.begin(source_governance.WORKER)
    try:
        asyncio.run(source_governance.run_pass())
    finally:
        pass_context.clear()
    return ctx


@pytest.mark.parametrize("step", ["holds", "waits"])
def test_the_content_part_alone_marks_a_pass_behind_for_work_it_could_do_at_once(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Fails when a released hold, or a wait, the content shards' part left for its time
    does not mark the pass behind: the next pass comes at the behind interval."""

    async def out_of_time(result: Any, stop_at: float) -> None:
        result.left = True

    ctx = _content_part_pass(monkeypatch, **{step: out_of_time})
    assert ctx.behind and ctx.behind_despite_failures and not ctx.idle and ctx.count == 0
    assert next_interval_seconds(worker_spec(source_governance.WORKER), ctx) == 30


def test_a_failure_that_stops_the_content_part_is_noted_and_does_not_mark_the_pass_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a failure that stops a step of the content shards' part marks the pass
    behind, which runs every leg of the worker at the behind interval for as long as the
    failure lasts: it is noted on the pass, whose next one comes at a partial pass's wait."""

    async def unread(result: Any, stop_at: float) -> None:
        raise ConnectionError("postgres is gone")

    ctx = _content_part_pass(monkeypatch, holds=unread)
    assert not ctx.behind and [what for what, *_ in ctx.failures] == ["content legal holds"]
    spec = worker_spec(source_governance.WORKER)
    assert next_interval_seconds(spec, ctx, partial=True) == spec.interval_seconds == 900


def test_a_waits_step_that_fails_after_a_full_page_of_holds_leaves_the_pass_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a failure of the waits step clears the work the holds step left, or keeps
    the pass at a partial pass's wait: a full page of holds marks the pass behind, the
    failure is noted, and the next pass comes at the behind interval."""

    async def full_page(result: Any, stop_at: float) -> None:
        result.holds, result.left = 100, True

    async def unread(result: Any, stop_at: float) -> None:
        raise ConnectionError("the directory is gone")

    ctx = _content_part_pass(monkeypatch, holds=full_page, waits=unread)
    assert ctx.behind and ctx.behind_despite_failures and not ctx.idle
    assert [what for what, *_ in ctx.failures] == ["content legal holds"]
    assert next_interval_seconds(worker_spec(source_governance.WORKER), ctx, partial=True) == 30


def test_the_sources_leg_alone_marks_a_pass_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    async def leg_pass(*, stop_at: float) -> hold_release.LegResult:
        return hold_release.LegResult()

    _sources_leg(monkeypatch, source_governance.source_governance.Tally(behind=True))
    monkeypatch.setattr(source_governance.hold_release, "run_pass", leg_pass)
    monkeypatch.setattr(source_governance, "record_pass", _record)
    ctx = pass_context.begin(source_governance.WORKER)
    try:
        asyncio.run(source_governance.run_pass())
    finally:
        pass_context.clear()
    assert ctx.behind and not ctx.idle


@pytest.mark.parametrize(
    ("rolling", "behind", "idle"),
    [
        ({"behind": True}, True, False),
        ({"purged_unrederived": 2}, False, False),
        ({"overdue": 1}, False, True),
    ],
)
def test_the_rolling_leg_counts_and_alone_marks_a_pass_behind(
    monkeypatch: pytest.MonkeyPatch, rolling: dict[str, Any], behind: bool, idle: bool
) -> None:
    async def leg_pass(*, stop_at: float) -> hold_release.LegResult:
        return hold_release.LegResult()

    tally = source_governance.rolling_sweep.Tally(**rolling)
    _sources_leg(monkeypatch, source_governance.source_governance.Tally(), rolling=tally)
    monkeypatch.setattr(source_governance.hold_release, "run_pass", leg_pass)
    monkeypatch.setattr(source_governance, "record_pass", _record)
    ctx = pass_context.begin(source_governance.WORKER)
    try:
        counts = asyncio.run(source_governance.run_pass())
    finally:
        pass_context.clear()
    # An overdue count alone is no work: the pass waits the worker's interval.
    assert counts["rolling_overdue"] == rolling.get("overdue", 0)
    assert ctx.public_counts["rolling_purged_unrederived"] == rolling.get("purged_unrederived", 0)
    assert (ctx.behind, ctx.idle) == (behind, idle)


def test_a_failed_rolling_leg_is_noted_and_the_release_leg_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run_once(*, stop_at: float, reads: Any) -> Any:
        raise OverloadedError("the removed sources read failed")

    async def leg_pass(*, stop_at: float) -> hold_release.LegResult:
        return hold_release.LegResult(released=2)

    _sources_leg(monkeypatch, source_governance.source_governance.Tally())
    monkeypatch.setattr(source_governance.rolling_sweep, "run_once", run_once)
    monkeypatch.setattr(source_governance.hold_release, "run_pass", leg_pass)
    monkeypatch.setattr(source_governance, "record_pass", _record)
    ctx = pass_context.begin(source_governance.WORKER)
    try:
        counts = asyncio.run(source_governance.run_pass())
    finally:
        pass_context.clear()
    assert counts["released"] == 2 and counts["rolling_sources"] == 0
    assert ctx.failures[0][:2] == ("rolling sweep", "OverloadedError")


@pytest.mark.parametrize("behind", [True, False])
def test_the_opt_out_leg_counts_its_rewrites_and_alone_marks_a_pass_behind(
    monkeypatch: pytest.MonkeyPatch, behind: bool
) -> None:
    async def leg_pass(*, stop_at: float) -> hold_release.LegResult:
        return hold_release.LegResult()

    optout = source_governance.attribution_optout.LegTally(1, 4, behind=behind)
    _sources_leg(monkeypatch, source_governance.source_governance.Tally(), optout=optout)
    monkeypatch.setattr(source_governance.hold_release, "run_pass", leg_pass)
    monkeypatch.setattr(source_governance, "record_pass", _record)
    ctx = pass_context.begin(source_governance.WORKER)
    try:
        counts = asyncio.run(source_governance.run_pass())
    finally:
        pass_context.clear()
    assert (counts["optout_namespaces"], counts["optout_rewritten"]) == (1, 4)
    assert ctx.public_counts["optout_rewritten"] == 4
    assert (ctx.behind, ctx.idle) == (behind, False)


def test_a_failed_opt_out_leg_is_noted_and_the_other_legs_counts_stand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def leg_pass(*, stop_at: float) -> hold_release.LegResult:
        return hold_release.LegResult(released=2)

    failed = OverloadedError("the listed namespaces read failed")
    _sources_leg(monkeypatch, source_governance.source_governance.Tally(), optout=failed)
    monkeypatch.setattr(source_governance.hold_release, "run_pass", leg_pass)
    monkeypatch.setattr(source_governance, "record_pass", _record)
    ctx = pass_context.begin(source_governance.WORKER)
    try:
        counts = asyncio.run(source_governance.run_pass())
    finally:
        pass_context.clear()
    assert counts["released"] == 2 and counts["optout_rewritten"] == 0
    assert ctx.failures[0][:2] == ("attribution opt-out", "OverloadedError")


def test_a_failed_sources_leg_is_noted_and_the_release_leg_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run_once(*, stop_at: float, reads: Any) -> Any:
        raise OverloadedError("the active sources read failed")

    async def leg_pass(*, stop_at: float) -> hold_release.LegResult:
        return hold_release.LegResult(released=2)

    _sources_leg(monkeypatch, None)
    monkeypatch.setattr(source_governance.source_governance, "run_once", run_once)
    monkeypatch.setattr(source_governance.hold_release, "run_pass", leg_pass)
    monkeypatch.setattr(source_governance, "record_pass", _record)
    ctx = pass_context.begin(source_governance.WORKER)
    try:
        counts = asyncio.run(source_governance.run_pass())
    finally:
        pass_context.clear()
    assert counts["released"] == 2 and counts["removed"] == 0
    assert ctx.count == 1 and ctx.failures[0][:2] == ("source governance", "OverloadedError")


def test_a_failed_catalogue_leg_is_noted_and_the_other_legs_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a failed deployment-wide read of the catalogue leg fails the pass or
    takes the other legs' counts with it."""

    async def catalog_once(*, refresh_stop_at: float, stop_at: float, reads: Any) -> Any:
        raise OverloadedError("the active sources read failed")

    async def leg_pass(*, stop_at: float) -> hold_release.LegResult:
        return hold_release.LegResult(released=2)

    _sources_leg(monkeypatch, source_governance.source_governance.Tally(removed=1))
    monkeypatch.setattr(source_governance.catalog_leg, "run_once", catalog_once)
    monkeypatch.setattr(source_governance.hold_release, "run_pass", leg_pass)
    monkeypatch.setattr(source_governance, "record_pass", _record)
    ctx = pass_context.begin(source_governance.WORKER)
    try:
        counts = asyncio.run(source_governance.run_pass())
    finally:
        pass_context.clear()
    assert counts["released"] == 2 and counts["removed"] == 1 and counts["tags_pending"] == 0
    assert ctx.count == 1 and ctx.failures[0][:2] == ("catalog retag", "OverloadedError")


def test_the_floor_leg_publishes_its_count_and_a_failed_count_is_noted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the floor leg leaves the gauge unset, runs past the pass's deadline,
    or when a failed count, or one that has not reached every labelled org, fails the
    pass, takes the other legs' counts with it, overwrites the last published count or,
    as the pass's only failure, brings the next pass sooner than the worker's interval."""

    async def leg_pass(*, stop_at: float) -> hold_release.LegResult:
        return hold_release.LegResult(released=2)

    published: list[int] = []
    monkeypatch.setattr(
        source_governance.metrics_gauges, "set_extractors_below_floor", published.append
    )
    monkeypatch.setattr(source_governance.hold_release, "run_pass", leg_pass)
    monkeypatch.setattr(source_governance, "record_pass", _record)
    floor_stops.clear()
    failures, sooner = [], []
    for floor in (3, OverloadedError("the label counts read failed"), None, 0):
        _sources_leg(monkeypatch, source_governance.source_governance.Tally(), floor=floor)
        ctx = pass_context.begin(source_governance.WORKER)
        started = time.monotonic()
        try:
            counts = asyncio.run(source_governance.run_pass())
        finally:
            pass_context.clear()
        assert counts["released"] == 2
        bound = source_governance.MAX_PASS_SECONDS
        assert started + bound <= floor_stops[-1] <= time.monotonic() + bound
        failures.append([f[:2] for f in ctx.failures])
        sooner.append(bool(ctx.failures) and not ctx.skip_partial_retry)
    assert published == [3, 0]
    assert failures == [[], [("extractor floor", "OverloadedError")], [], []]
    assert sooner == [False] * 4


def test_the_catalogue_leg_alone_marks_a_pass_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    async def leg_pass(*, stop_at: float) -> hold_release.LegResult:
        return hold_release.LegResult()

    catalog = source_governance.catalog_leg.Tally(behind=True)
    _sources_leg(monkeypatch, source_governance.source_governance.Tally(), catalog=catalog)
    monkeypatch.setattr(source_governance.hold_release, "run_pass", leg_pass)
    monkeypatch.setattr(source_governance, "record_pass", _record)
    ctx = pass_context.begin(source_governance.WORKER)
    try:
        asyncio.run(source_governance.run_pass())
    finally:
        pass_context.clear()
    assert ctx.behind and not ctx.idle


def test_a_pass_whose_only_work_was_an_index_refresh_counts_it_and_is_not_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the catalogue leg leaves its index refreshes out of its counts or of
    `any()`, or the status row drops their count: a pass that refreshed two namespaces
    would report no work, and would mark itself idle (`pass_context.mark_idle`), which
    says the pass found none."""

    async def leg_pass(*, stop_at: float) -> hold_release.LegResult:
        return hold_release.LegResult()

    catalog = source_governance.catalog_leg.Tally(indexed=2)
    _sources_leg(monkeypatch, source_governance.source_governance.Tally(), catalog=catalog)
    monkeypatch.setattr(source_governance.hold_release, "run_pass", leg_pass)
    monkeypatch.setattr(source_governance, "record_pass", _record)
    ctx = pass_context.begin(source_governance.WORKER)
    try:
        counts = asyncio.run(source_governance.run_pass())
    finally:
        pass_context.clear()
    assert counts["index_refreshed"] == 2
    assert public_counts_of(ctx)["index_refreshed"] == 2  # the status row keeps it
    assert not ctx.idle and not ctx.behind


def test_a_pass_that_did_nothing_is_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    async def leg_pass(*, stop_at: float) -> hold_release.LegResult:
        return hold_release.LegResult()

    _sources_leg(monkeypatch, source_governance.source_governance.Tally())
    monkeypatch.setattr(source_governance.hold_release, "run_pass", leg_pass)
    monkeypatch.setattr(source_governance, "record_pass", _record)
    ctx = pass_context.begin(source_governance.WORKER)
    try:
        asyncio.run(source_governance.run_pass())
    finally:
        pass_context.clear()
    assert ctx.idle and not ctx.behind
    assert next_interval_seconds(worker_spec(source_governance.WORKER), ctx) == 900


def test_the_behind_interval_setting_defaults_to_30() -> None:
    from server.settings import settings

    assert settings.knowledge_source_governance_behind_interval_seconds == 30
    assert worker_spec(source_governance.WORKER).behind_interval_seconds == 30
