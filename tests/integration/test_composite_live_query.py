# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A composite read run through `live.query` on the test's own ClickHouse, through the
real HTTP router in this process, over the linked corpus (`tests/fixtures/linked_corpus`)
and a live source over the run's error events: a reader of the namespace runs the
approved version, its search, fetch, query and live parts each answering its own status,
coverage, receipt and result; the read receipts of what the parts served are filed under
the reader; a newer pending version leaves the approved one running; the ledger row of a
call that reads no mirror keeps each part's status and milliseconds; a live part held
past the request's deadline is cut off while the others answer; a part in a namespace
the reader cannot read answers as one in a namespace that does not exist; and a reader
of another namespace, and a call of a name nobody approved, get the entry of an
operation that does not exist."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import time
import uuid
from typing import Any

import pytest

from server.core import instances
from server.knowledge.app import facet_reads
from server.knowledge.domain.facet_counts import DeclaredField
from server.live.app import engines
from server.memory.app import read_batch
from tests.fixtures import linked_corpus as corpus
from tests.fixtures.composite_decl import composite_decl
from tests.integration._eventually import eventually
from tests.integration._live_targets import LiveTargets, live_targets, post, token  # noqa: F401
from tests.integration._resources import unique_org
from tests.integration.fixtures_live import PARAMS, admin_token, live_app, registered  # noqa: F401

NAME = "blocker_fixes"
# The live source the `live` part reads, in the corpus's namespace.
LIVE_SOURCE = "parity"
ENG = corpus.ENG
# The text of the corpus's first issue: a search for it finds that issue.
TOPIC = f"The item {corpus.ISSUES[0]}."
HEX64 = re.compile(r"[0-9a-f]{64}")


def _declaration(**changes: Any) -> dict[str, Any]:
    """BLOCKER_FIXES with its `live` part counting the `api` errors through the live
    source, its search answering the one document the topic names (the corpus states no
    status facet), and its fetches following links of every authority (the corpus's are
    lead links)."""
    raw = composite_decl(live=True)
    parts = {p["id"]: p for p in raw["parts"]}
    parts["blockers"]["request"] = {"top_k": 1}
    for fetch in ("fixes", "lines"):
        parts[fetch]["request"]["links"]["authority"] = "all"
    parts["status"]["request"] = {
        "op": f"{ENG}/{LIVE_SOURCE}/count_by_service",
        "params": PARAMS,
    }
    return {**raw, **changes}


async def _corpus(ch_client: Any, monkeypatch: pytest.MonkeyPatch, label: str) -> str:
    """A fresh org holding the linked corpus, with its relations registered in `eng` and
    its `target_branch` facet declared by its sources as a source profile's facet rule
    declares it: the org."""

    async def declared_of(org: str, live: Any) -> dict[str, DeclaredField]:
        return {"target_branch": DeclaredField(frozenset({"keyword"}))}

    corpus.open_writers(monkeypatch)
    monkeypatch.setattr(facet_reads, "declared_of", declared_of)
    org = unique_org(label)
    corpus.add_fix_lines(ch_client, await corpus.seed(org, ch_client, version=time.time_ns()))
    return org


async def _with_live_source(app: Any, mint: Any, targets: LiveTargets, org: str) -> None:
    """The live source `parity` of `eng` over the run's error events, approved."""
    bearer = admin_token(mint, org, ENG)
    await registered(
        app, bearer, org, ENG, name=LIVE_SOURCE, spec="spec_parity.json", targets=targets
    )


async def _approved(app: Any, mint: Any, org: str, declaration: dict[str, Any]) -> str:
    """The digest of `declaration` set in `eng` by its admin and approved by a person."""
    admin = token(mint, org, ENG, "admin")
    stored = await post(app, admin, "knowledge.composite.set", {**declaration, "org": org})
    assert stored.status_code == 200, stored.text[:500]
    digest = stored.json()["digest"]
    person = mint(
        org=org,
        namespaces=[ENG],
        roles=["admin"],
        subject=f"ada-{org}@example.com",
        is_service_account=False,
    )
    approve = {"org": org, "namespace": ENG, "name": declaration["name"], "digest": digest}
    approved = await post(app, person, "knowledge.composite.approve", approve)
    assert approved.status_code == 200, approved.text[:500]
    return str(digest)


async def _run(app: Any, bearer: str, org: str, op: str, **body: Any) -> tuple[dict[str, Any], str]:
    """The one call entry `live.query` answers for `op` with the topic, and the request's
    id."""
    call = {"op": op, "params": {"topic": TOPIC}}
    r = await post(
        app, bearer, "live.query", {"org": org, "namespace": ENG, "calls": [call], **body}
    )
    assert r.status_code == 200, r.text[:500]
    [entry] = r.json()["calls"]
    return entry, r.headers["x-request-id"]


def _parts(entry: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {p["id"]: p for p in entry["parts"]}


async def _ledger_parts(org: str, request_id: str) -> str:
    """The `out_composite_parts` of the request's ledger row, once it has landed."""
    from server.core.ch import get_client
    from server.observability import events

    sql = (
        "SELECT args['out_composite_parts'] AS parts FROM loom.agent_events"
        " WHERE org = {org:String} AND operation = 'live.query'"
        " AND request_id = {rid:String}"
    )
    deadline = time.monotonic() + 30
    while True:
        await events.get_emitter().flush_now()
        rows = await get_client().query_all(sql, params={"org": org, "rid": request_id})
        if rows or time.monotonic() > deadline:
            return str(rows[0]["parts"]) if rows else ""
        await asyncio.sleep(0.5)


async def test_a_reader_runs_the_approved_composite_with_a_live_part(
    live_app: Any,
    live_targets: LiveTargets,
    mint_test_token: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Receipts are written once every live process can erase them; this one serves alone.
    monkeypatch.setattr(instances, "every_live_replica_at", lambda *_: True)
    org = await _corpus(ch_client, monkeypatch, "comp-run")
    await _with_live_source(live_app, mint_test_token, live_targets, org)
    digest = await _approved(live_app, mint_test_token, org, _declaration())
    viewer = token(mint_test_token, org, ENG, "viewer")
    entry, request_id = await _run(live_app, viewer, org, f"{ENG}/composite/{NAME}")

    assert entry["composite"]["name"] == NAME and entry["composite"]["digest"] == digest
    assert HEX64.fullmatch(entry["composite"]["receipt"])
    assert entry["params"] == {"topic": TOPIC}
    parts = _parts(entry)
    assert list(parts) == ["blockers", "branches", "fixes", "lines", "status"]
    for answered in ("blockers", "branches", "fixes", "lines", "status"):
        part = parts[answered]
        assert part["status"] in ("ok", "partial"), part
        assert part["coverage"]["legs"] and HEX64.fullmatch(part["receipt"]), part
    hits = [h["source_uri"] for h in parts["blockers"]["result"]["knowledge"]["results"]]
    assert hits == [corpus.ISSUES[0]]
    linked = {
        fetch: {n["address"] for n in parts[fetch]["result"]["graph"]["nodes"] if n["hop"] >= 1}
        for fetch in ("fixes", "lines")
    }
    # The first issue's fix, then that fix's backport.
    assert corpus.CHANGES[0] in linked["fixes"] and corpus.CHANGES[1] in linked["lines"]
    assert parts["branches"]["result"]["rows"] == [["main", 1], ["release-1", 1], ["release-2", 1]]
    status = parts["status"]
    assert status["status"] == "ok" and status["result"]["rows"] == [{"service": "api", "n": 3}]
    assert [leg["leg"] for leg in entry["coverage"]["legs"]] == [f"part:{p}" for p in parts]

    # What the parts served is receipted under the reader, as the call's own reads: the
    # issue the search found, the change the fixes fetch started from and the live op. A
    # search over the corpus files its rows privately, which no token reads through
    # `audit.reads`: both stores are read here directly.
    served = {corpus.ISSUES[0], corpus.CHANGES[0], "count_by_service"}

    async def receipts() -> list[dict[str, Any]]:
        # In a task of its own: it tags the statements of its context as the server's.
        await asyncio.create_task(read_batch._send_queued())
        rows = [
            {"item_key": key, "actor": actor, "operation": operation}
            for table in ("loom.read_receipts", "loom.read_receipts_private")
            for key, actor, operation in ch_client.query(
                f"SELECT item_key, actor, operation FROM {table} "
                "WHERE org = {org:String} AND request_id = {rid:String}",
                parameters={"org": org, "rid": request_id},
            ).result_rows
        ]
        return rows if served <= {row["item_key"] for row in rows} else []

    filed = await eventually(receipts, description="the parts' read receipts")
    assert {(row["actor"], row["operation"]) for row in filed} == {
        (f"viewer-{ENG}@example.com", "live.query")
    }

    admin = token(mint_test_token, org, ENG, "admin")
    # A newer version waiting for approval leaves the approved one running.
    newer = {**_declaration(), "org": org, "description": "A newer read."}
    pending = await post(live_app, admin, "knowledge.composite.set", newer)
    assert pending.status_code == 200 and pending.json()["state"] == "pending", pending.text
    again, _ = await _run(live_app, viewer, org, f"{ENG}/composite/{NAME}")
    assert again["composite"]["digest"] == digest


async def test_the_ledger_row_keeps_each_parts_status_and_milliseconds(
    live_app: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    # An org without the corpus: a request that reads the corpus's mirror leaves its row
    # in the private ledger, which keeps no measurement of its parts.
    org = unique_org("comp-ledger")
    await _with_live_source(live_app, mint_test_token, live_targets, org)
    await _approved(live_app, mint_test_token, org, _declaration())
    viewer = token(mint_test_token, org, ENG, "viewer")
    entry, request_id = await _run(live_app, viewer, org, f"{ENG}/composite/{NAME}")
    assert _parts(entry)["status"]["status"] == "ok"

    # Each part as the entry answers it, in the call's order, and no part's id.
    shown = await _ledger_parts(org, request_id)
    measured = [f"{p['status']}:{p['elapsed_ms'] or 0}" for p in entry["parts"]]
    assert shown == ",".join(measured), (shown, measured)


async def test_a_live_part_held_past_the_deadline_is_cut_off_while_the_others_answer(
    live_app: Any,
    live_targets: LiveTargets,
    mint_test_token: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = await _corpus(ch_client, monkeypatch, "comp-late")
    await _with_live_source(live_app, mint_test_token, live_targets, org)
    await _approved(live_app, mint_test_token, org, _declaration())
    served = engines.adapter

    def held(engine: str) -> Any:
        adapter = served(engine)
        if adapter is None:
            return None
        run = adapter.runner

        async def late(leg: Any, ctx: Any, /) -> Any:
            await asyncio.sleep(60)
            return await run(leg, ctx)

        return dataclasses.replace(adapter, runner=late)

    monkeypatch.setattr(engines, "adapter", held)
    viewer = token(mint_test_token, org, ENG, "viewer")
    began = time.monotonic()
    entry, _ = await _run(live_app, viewer, org, f"{ENG}/composite/{NAME}", deadline_ms=5000)
    assert time.monotonic() - began < 5.5
    parts = _parts(entry)
    assert (parts["status"]["status"], parts["status"]["reason"]) == ("cut_off", "deadline")
    for answered in ("blockers", "branches", "fixes"):
        assert parts[answered]["status"] in ("ok", "partial"), parts[answered]
    assert entry["status"] == "partial"


async def test_a_part_in_a_namespace_the_reader_cannot_read_answers_as_a_missing_one(
    live_app: Any, mint_test_token: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await _corpus(ch_client, monkeypatch, "comp-reach")
    held = composite_decl(cross_namespace=True)
    elsewhere = composite_decl(cross_namespace=True)
    elsewhere["name"] = "blocker_fixes_elsewhere"
    [target] = [p for p in elsewhere["parts"] if p["id"] == "ops_target"]
    target["request"] = {**target["request"], "namespace": f"nowhere-{uuid.uuid4().hex[:6]}"}
    for declaration in (held, elsewhere):
        await _approved(live_app, mint_test_token, org, declaration)
    reader = token(mint_test_token, org, ENG, "viewer")
    hidden, _ = await _run(live_app, reader, org, f"{ENG}/composite/{held['name']}")
    missing, _ = await _run(live_app, reader, org, f"{ENG}/composite/{elsewhere['name']}")
    assert _parts(hidden)["ops_target"] == _parts(missing)["ops_target"]
    assert _parts(hidden)["ops_target"]["status"] == "not_found"
    # A reader of both namespaces reads the part.
    both = mint_test_token(
        org=org, namespaces=[ENG, corpus.OPS], roles=["viewer"], subject="ops-reader"
    )
    shown, _ = await _run(live_app, both, org, f"{ENG}/composite/{held['name']}")
    assert _parts(shown)["ops_target"]["status"] in ("ok", "partial")


async def test_a_composite_the_caller_cannot_run_answers_as_a_missing_operation(
    live_app: Any, mint_test_token: Any
) -> None:
    org, tag = unique_org("comp-hidden"), uuid.uuid4().hex[:6]
    ns_a, ns_b = f"comp-a-{tag}", f"comp-b-{tag}"
    admin = token(mint_test_token, org, ns_a, "admin")
    declaration = {**composite_decl(), "org": org, "namespace": ns_a}
    stored = await post(live_app, admin, "knowledge.composite.set", declaration)
    assert stored.status_code == 200, stored.text[:500]
    person = mint_test_token(
        org=org,
        namespaces=[ns_a],
        roles=["admin"],
        subject="ada@example.com",
        is_service_account=False,
    )
    approve = {"org": org, "namespace": ns_a, "name": NAME, "digest": stored.json()["digest"]}
    approved = await post(live_app, person, "knowledge.composite.approve", approve)
    assert approved.status_code == 200, approved.text[:500]

    async def entry(bearer: str, ns: str, op: str) -> dict[str, Any]:
        """The call's entry, with the address it names, which its text repeats, as `<op>`."""
        body = {"org": org, "namespace": ns, "calls": [{"op": op, "params": {"topic": "crash"}}]}
        r = await post(live_app, bearer, "live.query", body)
        assert r.status_code == 200, r.text[:500]
        [answered] = r.json()["calls"]
        named: dict[str, Any] = json.loads(json.dumps(answered).replace(op, "<op>"))
        return named

    outsider = token(mint_test_token, org, ns_b, "viewer")
    held = await entry(outsider, ns_b, f"{ns_a}/composite/{NAME}")
    nobody = await entry(outsider, ns_b, f"{ns_a}/composite/never_declared")
    assert held == nobody
    assert (held["status"], held["reason"]) == ("not_found", "unknown_operation")
    assert "composite" not in held and "parts" not in held
    # A reader of the namespace calling a name nobody approved gets the same entry.
    reader = token(mint_test_token, org, ns_a, "viewer")
    unapproved = await entry(reader, ns_a, f"{ns_a}/composite/never_declared")
    assert unapproved == nobody
