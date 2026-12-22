"""A row whose removal entry lapsed is hidden from a reader who does not hold the removed
namespace: the reads of a document, a memory, a conversation turn, a record, a session
brief, a skill, a report, a working-memory block, a namespace snapshot, the evidence
export and the run manifest leave it out, and their statements over the labelled table
test `reach_removed`. A hidden version of a memory reads as absent where it decides: a
read at a past record time, the history and the change feed never serve the version
before it. A reader who holds the removed namespace, and an org with no removal entry,
read the plain namespace filter (docs/architecture/labels.md).

Seeds the label columns and the removal entry straight to the store: no op writes them
yet. A server process adopts the entry within one grant cache TTL. Skips without
LOOM_BASE_URL and LOOM_CH_HOST. The ClickHouse cases skip under the Postgres authority,
whose heads their seed does not reach; the Postgres cases seed the memory head in
`loom.memory_current` and the block in `loom.working_memory`, and run only under that
authority.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._op_timing import statements_by_call
from tests.integration._resources import unique_org
from tests.integration._skills import folder
from tests.integration.test_copy_rules_stored import ok, post

# One grant cache TTL (`grant_cache_ttl_seconds`) and a read.
_ADOPTED_S = float(os.environ.get("LOOM_GRANT_CACHE_TTL_SECONDS", "10")) + 5.0
_URI = "notes/plan.md"
_KEY = "plan_goals"
_ENTRY = "{removed}#0:default_label"
# A statement's test of the removals, over any alias of the row.
_TESTS_REMOVALS = re.compile(r"hasAny\((?:\w+\.)?reach_removed,")


def _skip_under_postgres(base: str) -> None:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        health = c.get("/health").json()
    if health.get("storage_authority") == "postgres":
        pytest.skip("the seed writes the label columns to ClickHouse alone")


def _seed(ch_client: Any, org: str, target: str, removed: str) -> None:
    """A newer version of the document carrying the entry, the entry on its chunks, and
    the removal row; `target` has no default label, so the entry lapsed."""
    entry = _ENTRY.format(removed=removed)
    params = {"org": org, "ns": target, "uri": _URI, "entry": entry}
    ch_client.command(
        "INSERT INTO loom.documents SELECT * REPLACE (version + 1 AS version,"
        " [{entry:String}] AS reach_removed) FROM loom.documents FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}",
        parameters=params,
    )
    ch_client.command(
        "ALTER TABLE loom.chunks UPDATE reach_removed = [{entry:String}]"
        " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
        " SETTINGS mutations_sync = 2",
        parameters=params,
    )
    _seed_removal(ch_client, org, target, removed)


def _seed_memory(ch_client: Any, org: str, target: str, removed: str) -> None:
    """A newer version of the memory row and of its vector carrying the entry, and the
    removal row."""
    params = {"org": org, "ns": target, "key": _KEY, "entry": _ENTRY.format(removed=removed)}
    for table in ("loom.memory", "loom.memory_embeddings"):
        ch_client.command(
            f"INSERT INTO {table} SELECT * REPLACE (version + 1 AS version,"
            f" [{{entry:String}}] AS reach_removed) FROM {table} FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}",
            parameters=params,
        )
    _seed_removal(ch_client, org, target, removed)


def _seed_removal(ch_client: Any, org: str, target: str, removed: str) -> None:
    ch_client.insert(
        "loom.label_removals",
        [[org, target, removed, 0, "default_label", 1]],
        column_names=["org", "namespace", "removed_namespace", "incarnation", "rule", "est_rows"],
    )


def _calls(base: str, token: str, org: str, ns: str) -> dict[str, httpx.Response]:
    """The reads of the document: a list, a by-id get and a search."""
    at = {"org": org, "namespace": ns}
    return {
        "knowledge.list": post(base, token, "knowledge.list", at),
        "knowledge.get": post(base, token, "knowledge.get", {**at, "source_uri": _URI}),
        "knowledge.search": post(
            base, token, "knowledge.search", {**at, "query": "quarterly plan", "top_k": 5}
        ),
    }


def _listed(r: httpx.Response) -> bool:
    assert r.status_code == 200, r.text[:300]
    return any(d.get("source_uri") == _URI for d in r.json().get("rows", []))


def _carried(
    ch_client: Any,
    calls: dict[str, httpx.Response],
    tables: frozenset[str] = frozenset({"loom.documents", "loom.chunks"}),
) -> dict[str, list[bool]]:
    """Per op, whether each of its statements over a labelled table tests the removals."""
    out: dict[str, list[bool]] = {}
    for op, r in calls.items():
        rid = r.headers["X-Request-Id"]
        stmts = statements_by_call(ch_client, op, [rid])[rid]
        out[op] = [
            bool(_TESTS_REMOVALS.search(s.query))
            for s in stmts
            if s.kind == "Select" and tables & s.tables
        ]
    return out


@pytest.mark.slow
def test_a_lapsed_removal_hides_the_document_from_a_reader_who_does_not_hold_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-lapse"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    ok(
        control_plane_url,
        writer,
        "knowledge.add",
        {
            "org": org,
            "namespace": target,
            "source_uri": _URI,
            "title": "Plan",
            "content": "The quarterly plan names three goals for the team.",
        },
    )
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    assert _listed(
        post(control_plane_url, lacking, "knowledge.list", {"org": org, "namespace": target})
    )

    _seed(ch_client, org, target, removed)

    def hidden() -> bool:
        r = post(control_plane_url, lacking, "knowledge.list", {"org": org, "namespace": target})
        return not _listed(r)

    wait_until(hidden, max_wait=_ADOPTED_S, description="the lapsed row hidden")
    calls = _calls(control_plane_url, lacking, org, target)
    assert calls["knowledge.get"].json()["found"] is False
    hits = calls["knowledge.search"].json().get("results", [])
    assert all(h.get("source_uri") != _URI for h in hits)
    # The scans test the removals; the keyed get reads the head writes share and applies
    # the same condition to the row it returns.
    carried = _carried(ch_client, calls)
    assert any(carried["knowledge.list"]) and any(carried["knowledge.search"]), carried

    # A reader who holds the removed namespace reads the row, under the plain filter.
    calls = _calls(control_plane_url, holding, org, target)
    assert _listed(calls["knowledge.list"])
    assert calls["knowledge.get"].json()["found"] is True
    for op, carried_by in _carried(ch_client, calls).items():
        assert not any(carried_by), op

    # Another org, with the same names and no removal entry, reads the plain filter.
    other = unique_org("label-plain")
    other_writer = mint_test_token(org=other, namespaces=[target], roles=["writer"])
    ok(
        control_plane_url,
        other_writer,
        "knowledge.add",
        {"org": other, "namespace": target, "source_uri": _URI, "title": "P", "content": "x"},
    )
    calls = _calls(control_plane_url, other_writer, other, target)
    for op, carried_by in _carried(ch_client, calls).items():
        assert not any(carried_by), op


_MEMORY = frozenset({"loom.memory", "loom.memory_embeddings"})


def _memory_calls(base: str, token: str, org: str, ns: str) -> dict[str, httpx.Response]:
    """The reads of the memory: a list, a search and the owner's org-wide report."""
    at = {"org": org, "namespace": ns, "agent": "bot", "user_id": "u1"}
    return {
        "memory.list": post(base, token, "memory.list", at),
        "memory.search": post(
            base, token, "memory.search", {**at, "query": "quarterly plan goals", "top_k": 5}
        ),
        "memory.owner_report": post(
            base, token, "memory.owner_report", {"org": org, "namespace": ns, "user_id": "u1"}
        ),
    }


def _memory_listed(r: httpx.Response) -> bool:
    assert r.status_code == 200, r.text[:300]
    return any(e.get("memory_key") == _KEY for e in r.json().get("entries", []))


@pytest.mark.slow
def test_a_lapsed_removal_hides_the_memory_from_a_reader_who_does_not_hold_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-lapse-memory"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    ok(
        control_plane_url,
        writer,
        "memory.set",
        {
            "org": org,
            "namespace": target,
            "agent": "bot",
            "user_id": "u1",
            "memory_key": _KEY,
            "value": "The quarterly plan names three goals for the team.",
        },
    )
    params = {"org": org, "ns": target, "key": _KEY}

    def embedded() -> bool:
        return bool(
            ch_client.query(
                "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {org:String}"
                " AND namespace = {ns:String} AND memory_key = {key:String}"
                " AND embedding_dim > 0",
                parameters=params,
            ).result_rows[0][0]
        )

    # The vector is seeded with the head: a vector written after the seed would not carry it.
    wait_until(embedded, max_wait=60.0, description="the memory's vector written")
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    at = {"org": org, "namespace": target, "agent": "bot", "user_id": "u1"}
    assert _memory_listed(post(control_plane_url, lacking, "memory.list", at))

    _seed_memory(ch_client, org, target, removed)

    def hidden() -> bool:
        return not _memory_listed(post(control_plane_url, lacking, "memory.list", at))

    wait_until(hidden, max_wait=_ADOPTED_S, description="the lapsed memory hidden")
    calls = _memory_calls(control_plane_url, lacking, org, target)
    hits = calls["memory.search"].json().get("results", [])
    assert all(h.get("memory_key") != _KEY for h in hits)
    assert calls["memory.owner_report"].json()["live_rows"] == 0
    carried = _carried(ch_client, calls, _MEMORY)
    for op in calls:
        assert any(carried[op]), (op, carried)

    # A reader who holds the removed namespace reads the row, under the plain filter.
    calls = _memory_calls(control_plane_url, holding, org, target)
    assert _memory_listed(calls["memory.list"])
    assert calls["memory.owner_report"].json()["live_rows"] == 1
    for op, carried_by in _carried(ch_client, calls, _MEMORY).items():
        assert not any(carried_by), op


def _write_memory(base: str, token: str, org: str, target: str) -> dict[str, Any]:
    return ok(
        base,
        token,
        "memory.set",
        {
            "org": org,
            "namespace": target,
            "agent": "bot",
            "user_id": "u1",
            "memory_key": _KEY,
            "value": "The quarterly plan names three goals for the team.",
        },
    )


def _keyed_calls(
    base: str, token: str, org: str, ns: str, memory_id: str
) -> dict[str, httpx.Response]:
    """The reads of the memory by its key, by its id and through its history."""
    at = {"org": org, "namespace": ns, "agent": "bot", "user_id": "u1", "memory_key": _KEY}
    return {
        "memory.get": post(base, token, "memory.get", at),
        "memory.get_by_id": post(
            base, token, "memory.get_by_id", {"org": org, "memory_id": memory_id}
        ),
        "memory.history": post(base, token, "memory.history", at),
    }


def _found(r: httpx.Response) -> bool:
    assert r.status_code == 200, r.text[:300]
    return bool(r.json().get("found"))


@pytest.mark.slow
def test_a_lapsed_removal_hides_the_memory_from_its_keyed_and_id_reads(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A key read and an id read answer as for a missing row, and the history leaves out
    the version that carries the entry; each tests the removals where versions are
    resolved. A reader who holds the removed namespace reads the row under the plain
    filter."""
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-lapse-keyed"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    memory_id = str(_write_memory(control_plane_url, writer, org, target)["memory_id"])
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    assert _found(_keyed_calls(control_plane_url, lacking, org, target, memory_id)["memory.get"])

    _seed_memory(ch_client, org, target, removed)
    at = {"org": org, "namespace": target, "agent": "bot", "user_id": "u1", "memory_key": _KEY}

    def hidden() -> bool:
        return not _found(post(control_plane_url, lacking, "memory.get", at))

    wait_until(hidden, max_wait=_ADOPTED_S, description="the lapsed memory hidden")
    calls = _keyed_calls(control_plane_url, lacking, org, target, memory_id)
    assert not _found(calls["memory.get_by_id"])
    head = post(control_plane_url, holding, "memory.get", at).json()
    assert head.get("found") and head["memory_id"] == memory_id
    versions = [row["version"] for row in calls["memory.history"].json()["rows"]]
    assert head["version"] not in versions
    for op, carried_by in _carried(ch_client, calls, frozenset({"loom.memory"})).items():
        assert any(carried_by), (op, carried_by)

    calls = _keyed_calls(control_plane_url, holding, org, target, memory_id)
    assert _found(calls["memory.get"]) and _found(calls["memory.get_by_id"])
    for op, carried_by in _carried(ch_client, calls, frozenset({"loom.memory"})).items():
        assert not any(carried_by), op


def _version(ch_client: Any, org: str, ns: str, text: str, at: datetime, entry: str) -> int:
    """One version of the key stamped `at`, carrying `entry` when it is set: the head, and
    through the history view its version row. Returns the version."""
    delta = at - datetime(1970, 1, 1, tzinfo=UTC)
    version = (delta.days * 86_400 + delta.seconds) * 1_000_000_000
    row = {
        "org": org,
        "namespace": ns,
        "agent": "bot",
        "user_id": "u1",
        "session_id": "-",
        "memory_key": _KEY,
        "memory_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{org}/{ns}/{_KEY}")),
        "memory_type": "semantic",
        "value": text,
        "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "version": version,
        "created_at": at,
        "updated_at": at,
        "actor": "human:first-writer",
        "source_class": "asserted",
        "reach_removed": [entry] if entry else [],
    }
    ch_client.insert("loom.memory", [list(row.values())], column_names=list(row))
    return version


@pytest.mark.slow
def test_a_lapsed_removal_hides_a_middle_version_where_it_decides(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Three versions of a key, the middle one carrying the entry. To a reader who does not
    hold the removed namespace, a read at a record time the middle version decides answers
    as for a missing key, never with the version before it; the history leaves the middle
    version out; and the change feed over its window lists no change. The history and the
    change feed test the removals; the read at a time judges the version at the bound by
    its own label columns. A reader who holds the removed namespace reads the middle
    version under the plain filter."""
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-lapse-past"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    now = datetime.now(UTC).replace(microsecond=0)
    times = [now - timedelta(hours=h) for h in (3, 2, 1)]
    texts = ["Ship on Tuesday.", "Ship on Wednesday.", "Ship on Thursday."]
    entry = _ENTRY.format(removed=removed)
    versions = [
        _version(ch_client, org, target, text, at, entry if i == 1 else "")
        for i, (text, at) in enumerate(zip(texts, times, strict=True))
    ]
    _seed_removal(ch_client, org, target, removed)
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    at = {"org": org, "namespace": target, "agent": "bot", "user_id": "u1", "memory_key": _KEY}
    half = timedelta(minutes=30)

    def calls(token: str) -> dict[str, httpx.Response]:
        window = {"since": (times[0] + half).isoformat(), "until": (times[1] + half).isoformat()}
        return {
            "memory.get": post(
                control_plane_url,
                token,
                "memory.get",
                {**at, "known_as_of": (times[1] + half).isoformat()},
            ),
            "memory.history": post(control_plane_url, token, "memory.history", at),
            "memory.changes": post(
                control_plane_url,
                token,
                "memory.changes",
                {"org": org, "namespace": target, **window},
            ),
        }

    def listed(r: httpx.Response) -> list[int]:
        assert r.status_code == 200, r.text[:300]
        return sorted(int(row["version"]) for row in r.json()["rows"])

    def hidden() -> bool:
        return versions[1] not in listed(post(control_plane_url, lacking, "memory.history", at))

    wait_until(hidden, max_wait=_ADOPTED_S, description="the lapsed version hidden")
    read = calls(lacking)
    assert not _found(read["memory.get"]), read["memory.get"].json()
    assert listed(read["memory.history"]) == [versions[0], versions[2]]
    assert read["memory.changes"].json()["changes"] == []
    for when, text in ((times[0], texts[0]), (times[2], texts[2])):
        r = post(
            control_plane_url,
            lacking,
            "memory.get",
            {**at, "known_as_of": (when + half).isoformat()},
        )
        assert _found(r) and r.json()["value"] == text, r.json()
    carried = _carried(ch_client, read, frozenset({"loom.memory", "loom.memory_versions"}))
    assert any(carried["memory.history"]) and any(carried["memory.changes"]), carried

    read = calls(holding)
    assert _found(read["memory.get"]) and read["memory.get"].json()["value"] == texts[1]
    assert listed(read["memory.history"]) == versions
    assert [c["kind"] for c in read["memory.changes"].json()["changes"]] == ["revised"]
    for op, carried_by in _carried(
        ch_client, read, frozenset({"loom.memory", "loom.memory_versions"})
    ).items():
        assert not any(carried_by), op


_PLAN = "The quarterly plan names three goals for the team."
_THREAD = "plan-review"
_SESSION = "plan-session"
_BRIEF = "work/plan"
_SKILL = "plan-goals"
_SCHEMA = {
    "name": "plan_owner",
    "fields": [{"name": "owner", "type": "string", "required": True}],
    "created_by": "label-lapse-test",
}


def _versioned(table: str) -> Callable[[Any, str, str, str], None]:
    """A seed of a newer version of each of the namespace's rows of `table`, carrying the
    entry."""

    def seed(ch_client: Any, org: str, target: str, entry: str) -> None:
        ch_client.command(
            f"INSERT INTO {table} SELECT * REPLACE (version + 1 AS version,"
            f" [{{entry:String}}] AS reach_removed) FROM {table} FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": org, "ns": target, "entry": entry},
        )

    return seed


def _rewritten(table: str) -> Callable[[Any, str, str, str], None]:
    """A seed of the entry on each of the namespace's rows of the append-only `table`."""

    def seed(ch_client: Any, org: str, target: str, entry: str) -> None:
        ch_client.command(
            f"ALTER TABLE {table} UPDATE reach_removed = [{{entry:String}}]"
            " WHERE org = {org:String} AND namespace = {ns:String} SETTINGS mutations_sync = 2",
            parameters={"org": org, "ns": target, "entry": entry},
        )

    return seed


def _write_record(base: str, token: str, org: str, target: str) -> None:
    ok(base, token, "memory_schema.register", {"org": org, "namespace": target, **_SCHEMA})
    ok(
        base,
        token,
        "memory.record.write",
        {
            "org": org,
            "namespace": target,
            "agent": "bot",
            "user_id": "u1",
            "schema_name": _SCHEMA["name"],
            "memory_key": _KEY,
            "fields": {"owner": {"value": "ana"}},
        },
    )


@dataclass(frozen=True)
class _Plane:
    """One labelled table: a write of its row, a seed of the entry on that row, and the read
    op that serves it. `tested` says a statement of the read tests the removals; a read
    that names the rows by the names alone applies the condition to the rows it fetched."""

    table: str
    write: Callable[[str, str, str, str], object]  # (base, token, org, namespace)
    seed: Callable[[Any, str, str, str], None]  # (ch_client, org, namespace, entry)
    op: str
    body: dict[str, Any]  # the read's fields beside `org` and `namespace`
    served: Callable[[dict[str, Any]], bool]
    role: str = "viewer"
    tested: bool = True


_PLANES = {
    "conversation": _Plane(
        "loom.conversations",
        lambda base, token, org, ns: ok(
            base,
            token,
            "conversation.append",
            {
                "org": org,
                "namespace": ns,
                "agent": "bot",
                "thread_id": _THREAD,
                "role": "user",
                "content": _PLAN,
            },
        ),
        _rewritten("loom.conversations"),
        "conversation.get",
        {"agent": "bot", "thread_id": _THREAD, "include_messages": True},
        lambda out: any(m["content"] == _PLAN for m in out.get("messages", [])),
    ),
    "record": _Plane(
        "loom.memory_records",
        _write_record,
        _versioned("loom.memory_records"),
        "memory.record.query",
        {"schema_name": _SCHEMA["name"]},
        lambda out: bool(out["rows"]),
    ),
    "brief": _Plane(
        "loom.session_briefs",
        lambda base, token, org, ns: ok(
            base,
            token,
            "session.brief_save",
            {
                "org": org,
                "namespace": ns,
                "agent": "bot",
                "brief_key": _BRIEF,
                "trigger": "manual",
                "sections": {"goal": _PLAN},
            },
        ),
        _versioned("loom.session_briefs"),
        "session.brief_list",
        {"agent": "bot", "state": "any"},
        lambda out: any(b["brief_key"] == _BRIEF for b in out["briefs"]),
    ),
    "skill": _Plane(
        "loom.skills",
        lambda base, token, org, ns: ok(
            base,
            token,
            "skill.save",
            {"org": org, "namespace": ns, "files": folder(_SKILL, description=_PLAN)},
        ),
        _rewritten("loom.skills"),
        "skill.list",
        {"namespace_scope": "this", "kind": "team", "state": "all"},
        lambda out: any(s["name"] == _SKILL for s in out["skills"]),
        # The acts are read by the names alone, and a skill one act of which the condition
        # hides is left out whole before the fold: a statement that left out only that act
        # would serve the skill's older version.
        tested=False,
    ),
    "report": _Plane(
        "loom.knowledge_reports",
        lambda base, token, org, ns: ok(
            base,
            token,
            "knowledge.reports.submit",
            {
                "org": org,
                "namespace": ns,
                "agent": "bot",
                "kind": "missing",
                "problem": "The quarterly plan names no owner.",
            },
        ),
        _versioned("loom.knowledge_reports"),
        "knowledge.reports.list",
        {},
        lambda out: bool(out["reports"]),
    ),
    "working_memory": _Plane(
        "loom.working_memory",
        lambda base, token, org, ns: ok(
            base,
            token,
            "working_memory.set",
            {"org": org, "namespace": ns, "agent": "bot", "content": _PLAN},
        ),
        _versioned("loom.working_memory"),
        "working_memory.render",
        {"agent": "bot"},
        lambda out: out["block_count"] > 0,
    ),
    "snapshot": _Plane(
        "loom.memory",
        _write_memory,
        _versioned("loom.memory"),
        "namespace.snapshot",
        {},
        lambda out: any(m["memory_key"] == _KEY for m in out["memories"]),
        role="admin",
    ),
    "evidence_export": _Plane(
        "loom.memory_chunks",
        lambda base, token, org, ns: ok(
            base,
            token,
            "memory.import_evidence",
            {
                "org": org,
                "namespace": ns,
                "agent": "bot",
                "chunks": [{"session_id": _SESSION, "content": _PLAN, "agent": "bot"}],
            },
        ),
        _rewritten("loom.memory_chunks"),
        "memory.export_evidence",
        {"kind": "chunks"},
        lambda out: any(c["content"] == _PLAN for c in out["chunks"]),
    ),
    "run_manifest": _Plane(
        "loom.memory",
        lambda base, token, org, ns: ok(
            base,
            token,
            "observe.record",
            {
                "org": org,
                "namespace": ns,
                "agent": "bot",
                "session_id": _SESSION,
                "tool_name": "Bash",
                "tool_input": {"command": "make plan"},
                "tool_output": _PLAN,
            },
        ),
        _versioned("loom.memory"),
        "context.pack",
        {"agent": "bot", "include_runs": True, "only_sections": ["runs"]},
        lambda out: _SESSION in out["sections"].get("runs", ""),
    ),
}


@pytest.mark.slow
@pytest.mark.parametrize("plane", sorted(_PLANES))
def test_a_lapsed_removal_hides_the_row_of_each_labelled_table(
    plane: str, control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """The read leaves the row out for a reader who does not hold the removed namespace, and
    one of its statements over the table tests the removals (`tested`); a reader who holds
    it, and a reader of another org with the same names and no removal entry, read the row
    under the plain filter."""
    _skip_under_postgres(control_plane_url)
    p = _PLANES[plane]
    label = plane.replace("_", "-")
    org, tag = unique_org(f"label-lapse-{label}"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    p.write(
        control_plane_url,
        mint_test_token(org=org, namespaces=[target], roles=["admin"]),
        org,
        target,
    )
    lacking = mint_test_token(org=org, namespaces=[target], roles=[p.role])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=[p.role])

    def read(token: str, at: str = org) -> dict[str, httpx.Response]:
        r = post(control_plane_url, token, p.op, {"org": at, "namespace": target, **p.body})
        assert r.status_code == 200, r.text[:300]
        return {p.op: r}

    def served(token: str, at: str = org) -> bool:
        return p.served(read(token, at)[p.op].json())

    wait_until(lambda: served(lacking), max_wait=30.0, description=f"the {plane} row served")
    p.seed(ch_client, org, target, _ENTRY.format(removed=removed))
    _seed_removal(ch_client, org, target, removed)
    wait_until(
        lambda: not served(lacking), max_wait=_ADOPTED_S, description=f"the lapsed {plane} hidden"
    )
    carried = _carried(ch_client, read(lacking), frozenset({p.table}))[p.op]
    assert any(carried) is p.tested, (plane, carried)

    calls = read(holding)
    assert p.served(calls[p.op].json()), plane
    carried = _carried(ch_client, calls, frozenset({p.table}))[p.op]
    assert not any(carried), (plane, carried)

    other = unique_org(f"label-plain-{label}")
    p.write(
        control_plane_url,
        mint_test_token(org=other, namespaces=[target], roles=["admin"]),
        other,
        target,
    )
    plain = mint_test_token(org=other, namespaces=[target], roles=[p.role])
    wait_until(
        lambda: served(plain, other), max_wait=30.0, description=f"the other org's {plane} row"
    )
    carried = _carried(ch_client, read(plain, other), frozenset({p.table}))[p.op]
    assert carried and not any(carried), (plane, carried)


async def _seed_head(dsn: str, org: str, target: str, removed: str) -> None:
    """The entry on the authority's head of the key, and the removal row."""
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "UPDATE loom.memory_current SET row = jsonb_set(row, '{reach_removed}',"
            " jsonb_build_array($4::text)) WHERE org = $1 AND namespace = $2 AND memory_key = $3",
            org,
            target,
            _KEY,
            _ENTRY.format(removed=removed),
        )
        await _seed_pg_removal(conn, org, target, removed)
    finally:
        await conn.close()


async def _seed_block(dsn: str, org: str, target: str, removed: str) -> None:
    """The entry on the authority's working-memory blocks of the namespace, and the removal
    row."""
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "UPDATE loom.working_memory SET reach_removed = ARRAY[$3::text]"
            " WHERE org = $1 AND namespace = $2",
            org,
            target,
            _ENTRY.format(removed=removed),
        )
        await _seed_pg_removal(conn, org, target, removed)
    finally:
        await conn.close()


async def _seed_pg_removal(conn: Any, org: str, target: str, removed: str) -> None:
    await conn.execute(
        "INSERT INTO loom.label_removals"
        " (org, namespace, removed_namespace, incarnation, rule, est_rows)"
        " VALUES ($1, $2, $3, 0, 'default_label', 1)",
        org,
        target,
        removed,
    )


def _postgres_dsn(base: str) -> str:
    """The Postgres a case seeds the authority's rows in; skips under the ClickHouse
    authority, or with no LOOM_PG_DSN."""
    with httpx.Client(base_url=base, timeout=30.0) as c:
        if c.get("/health").json().get("storage_authority") != "postgres":
            pytest.skip("the authority's heads are Postgres rows only under that authority")
    dsn = os.environ.get("LOOM_PG_DSN")
    if not dsn:
        pytest.skip("LOOM_PG_DSN names no Postgres to seed the head in")
    return dsn


@pytest.mark.slow
def test_a_lapsed_removal_hides_the_authoritys_head_from_its_keyed_and_id_reads(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Under the Postgres authority the key and id reads answer from `memory_current`,
    whose head read binds the condition: a head that carries a lapsed entry reads as
    missing to a reader who does not hold the removed namespace."""
    dsn = _postgres_dsn(control_plane_url)
    org, tag = unique_org("label-lapse-pg"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    memory_id = str(_write_memory(control_plane_url, writer, org, target)["memory_id"])
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    asyncio.run(_seed_head(dsn, org, target, removed))
    at = {"org": org, "namespace": target, "agent": "bot", "user_id": "u1", "memory_key": _KEY}

    def hidden() -> bool:
        return not _found(post(control_plane_url, lacking, "memory.get", at))

    wait_until(hidden, max_wait=_ADOPTED_S, description="the lapsed head hidden")
    calls = _keyed_calls(control_plane_url, lacking, org, target, memory_id)
    assert not _found(calls["memory.get_by_id"])
    calls = _keyed_calls(control_plane_url, holding, org, target, memory_id)
    assert _found(calls["memory.get"]) and _found(calls["memory.get_by_id"])


@pytest.mark.slow
def test_a_lapsed_removal_hides_the_authoritys_working_memory_block(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Under the Postgres authority a block holds the label columns as columns, and a get
    applies the condition to the block it fetched: a block that carries a lapsed entry
    reads as missing to a reader who does not hold the removed namespace."""
    dsn = _postgres_dsn(control_plane_url)
    org, tag = unique_org("label-lapse-block"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    at = {"org": org, "namespace": target, "agent": "bot"}
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    ok(control_plane_url, writer, "working_memory.set", {**at, "content": _PLAN})
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    assert _found(post(control_plane_url, lacking, "working_memory.get", at))
    asyncio.run(_seed_block(dsn, org, target, removed))

    def hidden() -> bool:
        return not _found(post(control_plane_url, lacking, "working_memory.get", at))

    wait_until(hidden, max_wait=_ADOPTED_S, description="the lapsed block hidden")
    assert _found(post(control_plane_url, holding, "working_memory.get", at))
