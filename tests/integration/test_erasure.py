"""erasure.request + erasure.status — scoped deletion.

Verifies:
  - user_id erasure deletes memory + memory_embeddings, leaving no tombstone; scrubs
    agent_events, the rows whose audience names the user included, and the entries of
    other callers' rows that name the user
  - user_id erasure deletes the newest-call rows of the subjects that name the user
  - user_id erasure deletes the exposure rows of the user's reads
  - other users' data is untouched
  - audit_log gets erasure.started + erasure.completed rows with chain
  - erasure.status returns the final state
  - namespace erasure deletes the namespace's memory + chunks, leaving no tombstone
  - other namespaces unaffected
  - a completed erasure carries its receipt: to the signed-in caller without its counts
    (`counts_withheld`), and in its ledger row and erasure.completed audit row a zero
    census that the two repeat, and that it deleted
  - a request that names the removed `purge` hears it in `ignored_args`
  - `memory.delete` still tombstones: delete is not erase
  - a ledger row past 89 days is not served
  - an erasure drops the index table's partitions of the namespaces in scope and its
    census counts none left; another namespace's index stays
  - a user or namespace erasure revokes the consents of its scope, then deletes them
  - a user erasure deletes the entity record that holds the user's verified email and the
    mention links naming it (in this process, over HTTP)
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

import pytest

from server.erasure.app import saga_steps

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))


# ch_client fixture comes from tests/conftest.py (env-aware so Cloud runs work)


def _withheld(receipt: dict) -> None:
    """A receipt as a caller with a principal reads it (an `erasure.request` answer or an
    `erasure.status`): its steps by name, each without its rows, and no census, residue or
    stores' counts (`receipts.counts_withheld`)."""
    assert receipt["counts_withheld"] is True, receipt
    assert receipt["census"] is None and receipt["residue"] == {}
    assert {s["rows_affected"] for s in receipt.get("steps") or []} <= {0}
    assert all(c["residue"] is None for c in receipt.get("copies_reached") or [])


def _kept(ch_client, erasure_id: str) -> tuple[dict[str, dict], dict[str, int]]:
    """The steps, by name, and the census of a completed erasure as its
    `erasure.completed` audit row keeps them: written whole, and cut only as a caller with
    a principal reads it."""
    rows = ch_client.query(
        "SELECT JSONExtractRaw(subject, 'steps'), JSONExtractRaw(subject, 'census')"
        " FROM loom.audit_log"
        " WHERE request_id = {rid:String} AND event_type = 'erasure.completed'",
        parameters={"rid": erasure_id},
    ).result_rows
    assert len(rows) == 1, rows
    steps, census = (json.loads(v) for v in rows[0])
    return {s["step"]: s for s in steps}, census


def _ledger_census(ch_client, erasure_id: str) -> dict[str, int]:
    """The census the erasure's terminal ledger row keeps."""
    rows = ch_client.query(
        "SELECT argMax(census, version) FROM loom.erasure_requests WHERE id = {rid:UUID}",
        parameters={"rid": erasure_id},
    ).result_rows
    return json.loads(rows[0][0])


@pytest.fixture
async def admin_agent(control_plane_url: str, mint_test_token, monkeypatch: pytest.MonkeyPatch):
    """An agent representing the platform admin who initiates erasures.

    Sets no timeout, so the erasure ops read for the time the server declares
    for them: under the Postgres storage authority an erasure first waits until
    no process can still be copying what it removes into ClickHouse
    (`pg.wait_out`), which outlasts the SDK's 60 s default. A timeout set here
    would be used instead of the declared one.

    Mints an admin-role token: erasure.request / status / export are all
    role=admin endpoints.
    """
    from loom import Agent

    ns = f"adm-{uuid.uuid4().hex[:6]}"
    # user_id erasure requires ORG_ADMIN or higher
    # (per-user scope isn't tied to a single namespace
    # so namespace-grant ADMIN isn't enough). namespace-scope
    # erasure also passes with ORG_ADMIN since it implies the
    # narrower namespace ADMIN.
    tok = mint_test_token(
        org="erasure-test-org", namespaces=["*"], roles=["org_admin", "admin", "writer"]
    )
    # The agents a test seeds this org with name no key: they take this one.
    monkeypatch.setenv("LOOM_API_KEY", tok)
    async with Agent(
        org="erasure-test-org",
        namespace=ns,
        agent="platform-admin",
        base_url=control_plane_url,
        api_key=tok,
    ) as a:
        yield a


# ============================================================
# user_id erasure
# ============================================================


@pytest.mark.slow
@pytest.mark.asyncio
async def test_user_id_erasure_deletes_memory(admin_agent, ch_client) -> None:
    """Alice's preferences + semantic memory are deleted, every version, and no tombstone
    is left; Bob's untouched."""
    from loom import Agent

    ns = admin_agent.namespace
    target_user = f"alice-{uuid.uuid4().hex[:6]}"

    async with Agent(
        org="erasure-test-org",
        namespace=ns,
        agent="dwaine",
        base_url=admin_agent.transport._base_url,
    ) as a:
        # Alice writes a few memories
        await a.memory.set(
            "prefers_json",
            True,
            memory_type="preference",
            user_id=target_user,
            wait_for_verdict=True,  # the erasure below counts its vector
        )
        await a.memory.set(
            "favorite_table",
            "events",
            memory_type="semantic",
            user_id=target_user,
            wait_for_verdict=True,
        )
        # Bob also writes (control). Distinct value from alice's
        # "prefers_json: True" — server/memory/app/conflicts.py canonicalizes
        # values and merges across users when the canonical form
        # matches (scope is (org, ns, customer, memory_type) — no
        # user_id filter). bob's True would merge into alice's row
        # and never reach loom.memory under bob's user_id.
        await a.memory.set(
            "prefers_yaml",
            "yaml-please",
            memory_type="preference",
            user_id="bob",
            wait_for_verdict=True,  # his vector is read below
        )
        # The ClickHouse assertions require the committed seeds to be published.
        listed = await a.memory.list(user_id=target_user)
        assert {"prefers_json", "favorite_table"} <= {
            row["memory_key"] for row in listed["entries"]
        }
        control = await a.memory.list(user_id="bob")
        assert "prefers_yaml" in {row["memory_key"] for row in control["entries"]}

    # Run erasure for alice
    result = await admin_agent.erasure.request_user_id(target_user, requester="ops@example.com")
    assert result["status"] == "completed"
    assert result["erasure_id"]

    # The per-step rows: the answer withholds them, the audit row keeps them
    _withheld(result)
    steps, census = _kept(ch_client, result["erasure_id"])
    # `memory.tombstone` stamps the rows the later steps read the keys from;
    # `memory.retire` deletes them and counts them
    assert steps["memory.retire"]["rows_affected"] >= 2
    assert (
        steps["memory_embeddings.tombstone"]["rows_affected"] >= 2
    )  # both prefs+semantic embedded
    # External systems: real-or-stub depending on config. In CI dev, the URLs
    # are unset so the stub backend reports rows_affected=0 with a "stub:
    # not configured" note.
    assert "langfuse.delete_user" in steps
    assert "clickstack.delete_user" in steps

    # CH check: no row of alice's is left, not even a tombstone; bob's stays live
    for table in ("loom.memory", "loom.memory_embeddings"):
        rows = ch_client.query(
            f"SELECT user_id, tombstoned_at FROM {table}"
            " WHERE org = 'erasure-test-org' AND namespace = {ns:String}",
            parameters={"ns": ns},
        ).result_rows
        assert not [r for r in rows if r[0] == target_user], (table, rows)
        bob_rows = [r for r in rows if r[0] == "bob"]
        assert bob_rows and all(r[1] is None for r in bob_rows), (table, rows)


@pytest.mark.slow
@pytest.mark.asyncio
async def test_user_id_erasure_scrubs_agent_events(admin_agent, ch_client) -> None:
    """agent_events.user_id replaced with '<erased>' to preserve cost rollups."""
    from loom import Agent

    ns = admin_agent.namespace
    target = f"carol-{uuid.uuid4().hex[:6]}"
    async with Agent(
        org="erasure-test-org",
        namespace=ns,
        agent="dwaine",
        base_url=admin_agent.transport._base_url,
    ) as a:
        await a.memory.set("k", 1, memory_type="semantic", user_id=target, wait_for_verdict=True)

    # Poll briefly for agent_events flush (100ms emitter cadence)
    import asyncio

    for _ in range(20):
        rows = ch_client.query(
            "SELECT count() FROM loom.agent_events WHERE user_id = {u:String}",
            parameters={"u": target},
        ).result_rows
        if int(rows[0][0]) >= 1:
            break
        await asyncio.sleep(0.1)

    await admin_agent.erasure.request_user_id(target, requester="ops@x.com")

    # After erasure, no agent_events rows should carry the target user_id
    rows = ch_client.query(
        "SELECT count() FROM loom.agent_events WHERE user_id = {u:String}",
        parameters={"u": target},
    ).result_rows
    assert int(rows[0][0]) == 0, "user_id should have been scrubbed from agent_events"


@pytest.mark.slow
@pytest.mark.asyncio
async def test_user_id_erasure_scrubs_the_audience_that_names_the_user(
    admin_agent, ch_client
) -> None:
    """A ledger row whose answer reached the user (`audience = user:<id>`) reads
    `<erased>` there and in its recall cause after the user's erasure and keeps its
    caller's user_id; a row answered to another user keeps both."""
    ns = admin_agent.namespace
    caller = f"cal-{uuid.uuid4().hex[:6]}"
    target, other = f"dana-{uuid.uuid4().hex[:6]}", f"eli-{uuid.uuid4().hex[:6]}"
    requests = {who: uuid.uuid4().hex for who in (target, other)}
    for who, request_id in requests.items():
        ch_client.command(
            "INSERT INTO loom.agent_events (ts, org, namespace, agent, user_id, session_id, "
            "operation, request_id, latency_ms, success, kind, audience, args) VALUES "
            "(now64(3), 'erasure-test-org', {ns:String}, 'bot', {caller:String}, '-', "
            "'memory.ask', {request:String}, 10, true, 'request', {audience:String}, "
            "map('recall_cause', 'notes/plan.md'))",
            parameters={
                "ns": ns,
                "caller": caller,
                "request": request_id,
                "audience": f"user:{who}",
            },
        )

    await admin_agent.erasure.request_user_id(target, requester="ops@x.com")

    rows = dict(
        ch_client.query(
            "SELECT request_id, (user_id, audience, args['recall_cause']) FROM loom.agent_events "
            "WHERE org = 'erasure-test-org' AND request_id IN {ids:Array(String)}",
            parameters={"ids": list(requests.values())},
        ).result_rows
    )
    assert rows[requests[target]] == (caller, "<erased>", "<erased>")
    assert rows[requests[other]] == (caller, f"user:{other}", "notes/plan.md")


@pytest.mark.slow
@pytest.mark.asyncio
async def test_user_id_erasure_scrubs_the_entries_of_other_callers_that_name_the_user(
    admin_agent, ch_client
) -> None:
    """A ledger row of another caller whose `subject` entry is the user's id, alone or
    after `user:` in another letter case, reads `<erased>` there and in the digest of its
    arguments after the user's erasure, keeps its `role` entry and its caller's user_id,
    and is counted by the step; a row whose entry names another user keeps every entry."""
    ns = admin_agent.namespace
    suffix = uuid.uuid4().hex[:6]
    caller, target, other = f"ci-{suffix}", f"u1-{suffix}", f"u2-{suffix}"
    subjects = {"alone": target, "principal": f"User:{target.upper()}", "other": other}
    requests = {name: uuid.uuid4().hex for name in subjects}
    for name, subject in subjects.items():
        ch_client.command(
            "INSERT INTO loom.agent_events (ts, org, namespace, agent, user_id, session_id, "
            "operation, request_id, latency_ms, success, kind, args) VALUES "
            "(now64(3), 'erasure-test-org', {ns:String}, 'bot', {caller:String}, '-', "
            "'grants.create', {request:String}, 10, true, 'request', "
            "map('_sha256', '0123456789abcdef', 'role', 'viewer', 'subject', {subject:String}))",
            parameters={"ns": ns, "caller": caller, "request": requests[name], "subject": subject},
        )

    result = await admin_agent.erasure.request_user_id(target, requester="ops@x.com")
    assert result["status"] == "completed"
    _withheld(result)
    steps, census = _kept(ch_client, result["erasure_id"])
    assert steps["agent_events.scrub"]["rows_affected"] == 2

    rows = dict(
        ch_client.query(
            "SELECT request_id, (user_id, args['subject'], args['_sha256'], args['role']) "
            "FROM loom.agent_events "
            "WHERE org = 'erasure-test-org' AND request_id IN {ids:Array(String)}",
            parameters={"ids": list(requests.values())},
        ).result_rows
    )
    assert rows[requests["alone"]] == (caller, "<erased>", "<erased>", "viewer")
    assert rows[requests["principal"]] == (caller, "<erased>", "<erased>", "viewer")
    assert rows[requests["other"]] == (caller, other, "0123456789abcdef", "viewer")


@pytest.mark.slow
@pytest.mark.asyncio
async def test_user_id_erasure_scrubs_the_subject_and_the_carrier_that_name_the_user(
    admin_agent, ch_client
) -> None:
    """A ledger row whose `subject` is the user's id in another letter case reads
    `<erased>` there, in its `memory_key` and in its `memory_key` entry after the user's
    erasure and keeps its `user_id`; a row whose `impersonated_by` is the user's id reads
    `<erased>` there and in what it pointed at and keeps its `subject`; the step counts
    both. A row whose `subject` is another user, and another end user's row whose
    `impersonated_by` is the user's id, keep every column."""
    ns = admin_agent.namespace
    suffix = uuid.uuid4().hex[:6]
    target, other = f"u1-{suffix}", f"u2-{suffix}"
    callers = {
        "own": (target.upper(), ""),
        "carried-by": (other, target),
        "other": (other, ""),
        "end-user": (f"user:{other}", target),
    }
    requests = {name: uuid.uuid4().hex for name in callers}
    for name, (subject, carrier) in callers.items():
        ch_client.command(
            "INSERT INTO loom.agent_events (ts, org, namespace, agent, user_id, session_id, "
            "operation, request_id, latency_ms, success, kind, subject, impersonated_by, "
            "memory_key, args) VALUES "
            "(now64(3), 'erasure-test-org', {ns:String}, 'bot', '-', '-', "
            "'memory.get', {request:String}, 10, true, 'request', {subject:String}, "
            "{carrier:String}, 'notes/one', map('memory_key', 'notes/one'))",
            parameters={
                "ns": ns,
                "request": requests[name],
                "subject": subject,
                "carrier": carrier,
            },
        )

    result = await admin_agent.erasure.request_user_id(target, requester="ops@x.com")
    assert result["status"] == "completed"
    _withheld(result)
    steps, census = _kept(ch_client, result["erasure_id"])
    assert steps["agent_events.scrub"]["rows_affected"] == 2

    rows = dict(
        ch_client.query(
            "SELECT request_id, "
            "(user_id, subject, impersonated_by, memory_key, args['memory_key']) "
            "FROM loom.agent_events "
            "WHERE org = 'erasure-test-org' AND request_id IN {ids:Array(String)}",
            parameters={"ids": list(requests.values())},
        ).result_rows
    )
    erased = "<erased>"
    assert rows[requests["own"]] == ("-", erased, "", erased, erased)
    assert rows[requests["carried-by"]] == ("-", other, erased, erased, erased)
    assert rows[requests["other"]] == ("-", other, "", "notes/one", "notes/one")
    assert rows[requests["end-user"]] == (
        "-",
        f"user:{other}",
        target,
        "notes/one",
        "notes/one",
    )


@pytest.mark.slow
@pytest.mark.asyncio
async def test_user_id_erasure_deletes_the_newest_call_rows_of_the_subjects_that_name_the_user(
    admin_agent, ch_client
) -> None:
    """The newest-call row keyed by the user's id in another letter case and the one keyed
    by `user:` and the id are read no more after the user's erasure, and the step counts
    both; the row of another user and the row keyed by `sa:` and the id are as written."""
    suffix = uuid.uuid4().hex[:6]
    target, other = f"u1-{suffix}", f"u2-{suffix}"
    subjects = [target.upper(), f"user:{target}", other, f"sa:{target}"]
    ch_client.command(
        "INSERT INTO loom.subject_last_seen (org, subject, last_seen, ts_hwm) "
        "SELECT 'erasure-test-org', subject, maxState(ts), max(ts) FROM ("
        "SELECT arrayJoin({subjects:Array(String)}) AS subject, "
        "toDateTime64('2026-01-01 00:00:00', 3) AS ts) GROUP BY subject",
        parameters={"subjects": subjects},
    )

    def newest_calls() -> dict:
        return dict(
            ch_client.query(
                "SELECT subject, maxMerge(last_seen) FROM loom.subject_last_seen "
                "WHERE org = 'erasure-test-org' AND subject IN {subjects:Array(String)} "
                "GROUP BY subject",
                parameters={"subjects": subjects},
            ).result_rows
        )

    written = newest_calls()
    assert sorted(written) == sorted(subjects)

    result = await admin_agent.erasure.request_user_id(target, requester="ops@x.com")
    assert result["status"] == "completed"
    _withheld(result)
    steps, census = _kept(ch_client, result["erasure_id"])
    assert steps["subject_last_seen.delete"]["rows_affected"] == 2

    assert newest_calls() == {s: written[s] for s in (other, f"sa:{target}")}


@pytest.mark.slow
@pytest.mark.asyncio
async def test_user_id_erasure_deletes_the_projection_failures_its_writes_left(
    admin_agent, ch_client
) -> None:
    """A failed projection keeps the bulk write's entries, its writer in the payload:
    a user erasure deletes that user's, and leaves another's."""
    import json

    ns = admin_agent.namespace
    target = f"dora-{uuid.uuid4().hex[:6]}"
    ch_client.insert(
        "loom.memory_projection_failures",
        [
            [uuid.uuid4(), "erasure-test-org", ns, "entity_triples", json.dumps({"user_id": who})]
            for who in (target, "bob")
        ],
        column_names=["failure_id", "org", "namespace", "projection", "payload"],
    )

    result = await admin_agent.erasure.request_user_id(target, requester="ops@example.com")
    assert result["status"] == "completed"
    _withheld(result)
    steps, census = _kept(ch_client, result["erasure_id"])
    assert steps["projection_failures.delete"]["rows_affected"] == 1
    rows = ch_client.query(
        "SELECT JSONExtractString(payload, 'user_id') FROM loom.memory_projection_failures"
        " WHERE org = 'erasure-test-org' AND namespace = {ns:String}",
        parameters={"ns": ns},
    ).result_rows
    assert [r[0] for r in rows] == ["bob"]


# Each graph table, and its rows that name the entity: by length, as the name is too
# long to bind.
_NAMES_IT = {
    "loom.entity_triple_memories": "length(object) > 100000",
    "loom.entity_triples": "length(object) > 100000",
    "loom.entity_edge_memories": "length(entity_a) > 100000",
    "loom.entity_edges": "length(entity_a) > 100000",
    "loom.entity_communities": "greatest(length(entity), length(label)) > 100000",
}


@pytest.mark.slow
@pytest.mark.asyncio
async def test_user_id_erasure_deletes_a_graph_with_an_entity_name_past_a_form_field(
    admin_agent, ch_client
) -> None:
    """An entity name longer than one form field carries (a write cap bounds new names,
    not stored ones): the user's triples, edges and communities naming it still go."""
    from loom import Agent

    from tests.integration._eventually import eventually

    org = "erasure-test-org"
    ns = admin_agent.namespace
    target = f"gail-{uuid.uuid4().hex[:6]}"
    huge = "harbour " * 20_000  # 160 KB, past ClickHouse's 128 KiB field limit
    async with Agent(
        org=org,
        namespace=ns,
        agent="dwaine",
        base_url=admin_agent.transport._base_url,
    ) as a:
        await a.memory.set("port", "The port is busy", memory_type="semantic", user_id=target)

    async def owner_visible() -> bool:
        rows = ch_client.query(
            "SELECT 1 FROM loom.memory WHERE org = {org:String} AND namespace = {ns:String} "
            "AND user_id = {uid:String} AND memory_key = 'port' LIMIT 1",
            parameters={"org": org, "ns": ns, "uid": target},
        ).result_rows
        return bool(rows)

    # graph_links.delete finds these links through the owner's loom.memory key, and under
    # Postgres authority pg_memory.delete removes an owner revision not yet published there.
    await eventually(owner_visible, description="the graph's owner is visible in ClickHouse")

    ch_client.insert(
        "loom.entity_triple_memories",
        [[org, ns, "user", "works_at", huge, "port"]],
        column_names=["org", "namespace", "subject", "relation", "object", "memory_key"],
    )
    ch_client.insert(
        "loom.entity_triples",
        [[org, ns, "user", "works_at", huge]],
        column_names=["org", "namespace", "subject", "relation", "object"],
    )
    ch_client.insert(
        "loom.entity_edge_memories",
        [[org, ns, huge, "user", "port"]],
        column_names=["org", "namespace", "entity_a", "entity_b", "memory_key"],
    )
    ch_client.insert(
        "loom.entity_edges",
        [[org, ns, huge, "user"]],
        column_names=["org", "namespace", "entity_a", "entity_b"],
    )
    ch_client.insert(
        "loom.entity_communities",
        [[org, ns, huge, 1, huge], [org, ns, "user", 1, huge]],
        column_names=["org", "namespace", "entity", "community_id", "label"],
    )

    result = await admin_agent.erasure.request_user_id(target, requester="ops@example.com")
    assert result["status"] == "completed", result
    _withheld(result)
    steps, census = _kept(ch_client, result["erasure_id"])
    # the triple, the edge and the two communities go with the links that alone held them
    assert steps["graph_links.delete"]["rows_affected"] >= 4
    for table, names_it in _NAMES_IT.items():
        left = ch_client.query(
            f"SELECT count() FROM {table} "
            f"WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {names_it}",
            parameters={"org": org, "ns": ns},
        ).result_rows[0][0]
        assert left == 0, table


@pytest.mark.slow
@pytest.mark.asyncio
async def test_user_id_erasure_deletes_the_exposure_rows_of_the_users_reads(
    admin_agent, ch_client
) -> None:
    """A read's exposure row reaches the table in the process's read batch, after its
    answer. A user erasure run once it landed deletes it, and its census counts none."""
    from tests.integration._eventually import eventually

    target = f"erin-{uuid.uuid4().hex[:6]}"
    await admin_agent.memory.set(
        "diet", "erin is vegetarian", memory_type="preference", user_id=target
    )
    for _ in range(3):
        listed = await admin_agent.memory.list(user_id=target)
        assert "diet" in {row["memory_key"] for row in listed["entries"]}

    def exposures() -> int:
        found = ch_client.query(
            "SELECT count() FROM loom.memory_exposures"
            " WHERE org = 'erasure-test-org' AND user_id = {u:String}",
            parameters={"u": target},
        )
        return int(found.result_rows[0][0])

    async def landed() -> bool:
        return exposures() == 3

    await eventually(landed, description="the exposure rows of the three reads")
    result = await admin_agent.erasure.request_user_id(target, requester="ops@example.com")
    assert result["status"] == "completed"
    _withheld(result)
    steps, census = _kept(ch_client, result["erasure_id"])
    assert steps["memory_exposures.delete"]["rows_affected"] == 3
    assert census["loom.memory_exposures"] == 0
    assert exposures() == 0


@pytest.mark.asyncio
async def test_erasure_writes_audit_chain(admin_agent, ch_client) -> None:
    """started + completed rows land in audit_log with consistent hashes."""
    target = f"dan-{uuid.uuid4().hex[:6]}"

    result = await admin_agent.erasure.request_user_id(target, requester="legal@x.com")
    erasure_id = result["erasure_id"]

    rows = ch_client.query(
        """
        SELECT event_type, actor, JSONExtractString(subject, 'requester')
        FROM loom.audit_log
        WHERE request_id = {rid:String}
        ORDER BY ts ASC
        """,
        parameters={"rid": erasure_id},
    ).result_rows
    event_types = [r[0] for r in rows]
    assert "erasure.started" in event_types
    assert "erasure.completed" in event_types
    # The actor is the token's principal; the body's requester rides in the subject.
    assert all(r[1] == "process:test-suite" for r in rows)
    assert all(r[2] == "legal@x.com" for r in rows)


@pytest.mark.asyncio
async def test_erasure_status_returns_completed(admin_agent) -> None:
    target = f"eve-{uuid.uuid4().hex[:6]}"
    result = await admin_agent.erasure.request_user_id(target, requester="ops@x.com")

    status = await admin_agent.erasure.status(result["erasure_id"])
    assert status is not None
    assert status["status"] == "completed"
    assert status["scope_type"] == "user_id"
    assert status["scope_value"] == target
    assert status["completed_at"] is not None


@pytest.mark.asyncio
async def test_status_for_unknown_id_returns_none(admin_agent) -> None:
    nonexistent = "00000000-0000-0000-0000-000000000000"
    assert await admin_agent.erasure.status(nonexistent) is None


# ============================================================
# namespace erasure
# ============================================================


@pytest.mark.slow
@pytest.mark.asyncio
async def test_namespace_erasure_deletes_only_target(admin_agent, ch_client) -> None:
    """Erasing namespace X deletes every row of it, leaving no tombstone or superseded
    chunk, and must not affect namespace Y."""
    from loom import Agent

    ns_target = f"erase-me-{uuid.uuid4().hex[:6]}"
    ns_keeper = f"keep-me-{uuid.uuid4().hex[:6]}"

    for ns in (ns_target, ns_keeper):
        async with Agent(
            org="erasure-test-org",
            namespace=ns,
            agent="dwaine",
            base_url=admin_agent.transport._base_url,
        ) as a:
            await a.memory.set(
                "k1",
                {"data": ns},
                memory_type="semantic",
                wait_for_verdict=True,  # the kept namespace's vector is read below
            )
            await a.knowledge.add(
                "Some content for the namespace",
                source_uri=f"src://{ns}",
                tags=["test"],
            )
            listed = await a.memory.list()
            assert any(row["memory_key"] == "k1" for row in listed["entries"])

    # Erase ns_target
    result = await admin_agent.erasure.request_namespace(ns_target, requester="ops@example.com")
    assert result["status"] == "completed"

    _withheld(result)
    steps, census = _kept(ch_client, result["erasure_id"])
    assert steps["memory.tombstone"]["rows_affected"] >= 1
    assert steps["chunks.supersede"]["rows_affected"] >= 1

    # No target row is left, not even a tombstone or a superseded version; keeper live
    for table, retired in (
        ("loom.memory", "tombstoned_at"),
        ("loom.memory_embeddings", "tombstoned_at"),
        ("loom.chunks", "doc_superseded_at"),
        ("loom.documents", "superseded_at"),
    ):
        rows = ch_client.query(
            f"SELECT namespace, {retired} FROM {table}"
            " WHERE org = 'erasure-test-org' AND namespace IN ({t:String}, {k:String})",
            parameters={"t": ns_target, "k": ns_keeper},
        ).result_rows
        assert not [r for r in rows if r[0] == ns_target], (table, rows)
        keeper = [r for r in rows if r[0] == ns_keeper]
        assert keeper and all(r[1] is None for r in keeper), (table, rows)
    # and the census counted every row of the scope: all zero
    assert census and set(census.values()) == {0}


# ============================================================
# the receipt
# ============================================================


@pytest.mark.slow
@pytest.mark.asyncio
async def test_a_completed_erasure_carries_its_receipt(admin_agent, ch_client) -> None:
    """Every substrate the census counted, each at zero, and that the saga deleted;
    the request's answer, the status and the audit row agree."""
    target = f"rita-{uuid.uuid4().hex[:6]}"
    await admin_agent.memory.set(
        "diet", "rita is vegetarian", memory_type="preference", user_id=target
    )

    result = await admin_agent.erasure.request_user_id(target, requester="ops@example.com")
    assert result["status"] == "completed"
    # The caller has a principal: the answer names the steps and the stores, no count.
    _withheld(result)
    assert result["purge"] is True and result["ignored_args"] == []
    census = _ledger_census(ch_client, result["erasure_id"])
    assert census and set(census.values()) == {0}, census
    assert {"loom.memory", "loom.memory_versions", "loom.conversations"} <= set(census)

    status = await admin_agent.erasure.status(result["erasure_id"])
    _withheld(status)
    assert status["purge"] is True
    assert status["verified_at"] is not None and status["residue_count"] == 0
    # The audit row keeps a copy of the counts that outlives the ledger row.
    assert _kept(ch_client, result["erasure_id"])[1] == census


@pytest.mark.asyncio
async def test_a_ledger_row_past_89_days_is_not_served(admin_agent, ch_client) -> None:
    """The TTL drops a saga's rows part by part at 90 days, so a read stops at 89: an
    older checkpoint could otherwise outlive the terminal row and read as the state."""
    # Hours since the request: just inside the read window, and just past it.
    ids = {hours: str(uuid.uuid4()) for hours in (88 * 24, 89 * 24 + 1)}
    for hours, erasure_id in ids.items():
        ch_client.command(
            "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester,"
            " status, requested_at, completed_at, version)"
            " SELECT {id:UUID}, {org:String}, 'namespace', {ns:String}, 'ops@example.com',"
            " 'completed', now() - INTERVAL {h:UInt32} HOUR, now() - INTERVAL {h:UInt32} HOUR, 1",
            parameters={
                "id": erasure_id,
                "org": admin_agent.org,
                "ns": f"rcpt-{uuid.uuid4().hex[:6]}",
                "h": hours,
            },
        )
    assert (await admin_agent.erasure.status(ids[88 * 24]))["status"] == "completed"
    assert await admin_agent.erasure.status(ids[89 * 24 + 1]) is None


@pytest.mark.slow
@pytest.mark.asyncio
async def test_a_request_naming_the_removed_purge_hears_it_ignored(admin_agent, ch_client) -> None:
    """Every saga deletes, whatever was asked: `purge` is accepted, unused and named."""
    ns = f"rcpt-{uuid.uuid4().hex[:6]}"
    result = await admin_agent.transport.post(
        "/v1/erasure.request",
        {
            "org": admin_agent.org,
            "scope_type": "namespace",
            "scope_value": ns,
            "requester": "ops@example.com",
            "purge": False,
        },
    )
    assert result["status"] == "completed"
    assert result["purge"] is True and result["ignored_args"] == ["purge"]
    status = await admin_agent.erasure.status(result["erasure_id"])
    _withheld(status)
    assert status["purge"] is True
    census = _ledger_census(ch_client, result["erasure_id"])
    assert census and set(census.values()) == {0}


@pytest.mark.slow
@pytest.mark.asyncio
async def test_memory_delete_still_tombstones_and_an_erasure_deletes_the_tombstone(
    admin_agent,
) -> None:
    """Delete is not erase: a point delete keeps its row, tombstoned; the user's erasure
    then leaves no row at all, the tombstone included."""
    user = f"tess-{uuid.uuid4().hex[:6]}"
    await admin_agent.memory.set("scratch", "to delete", memory_type="semantic", user_id=user)
    await admin_agent.memory.delete("scratch", user_id=user)

    async def keys() -> set[str]:
        out = await admin_agent.erasure.export_user_id(
            user, requester="ops@example.com", include_tombstoned=True
        )
        return {r["memory_key"] for r in out["memory"]["rows"]}

    assert "scratch" in await keys()
    result = await admin_agent.erasure.request_user_id(user, requester="ops@example.com")
    assert result["status"] == "completed"
    assert "scratch" not in await keys()


# ============================================================
# a bot's consents to read as a person
# ============================================================


@pytest.mark.slow
@pytest.mark.asyncio
async def test_an_erasure_revokes_then_deletes_the_consents_of_its_scope(
    admin_agent, ch_client
) -> None:
    """The consent a user gave a bot, and another person's consent naming a namespace, are
    revoked (their ids refused as the parent of a token) and then deleted, every version,
    by a user and a namespace erasure; a consent outside both scopes stays. The consent
    that names the namespace was renewed to add it, so its first version does not: that
    version goes too, or it would be served as the consent again. A consent renewed to
    drop the namespace stays live as its newest version, and only its first version,
    which names the namespace, goes."""
    from loom import Agent

    from server.auth import consent, revocation
    from tests.integration import _in_process

    org, tag = "erasure-test-org", uuid.uuid4().hex[:6]
    user, other, ns = f"ada-{tag}", f"bob-{tag}", f"erase-consent-{tag}"
    bot = f"helper{tag}"

    async def given(person: str, namespaces: list[str]) -> str:
        async with _in_process.stores():
            roles = [(n, "viewer") for n in namespaces]
            seen = consent.Seen()
            await consent.record(org, bot, person, roles=roles, days=30, seen=seen)
        assert seen.consent is not None
        return seen.consent.consent_id

    def naming(cid: str) -> int:
        return int(
            ch_client.query(
                "SELECT count() FROM loom.delegation_consents WHERE org = {org:String}"
                " AND consent_id = {cid:String} AND arrayExists(p -> p.1 = {ns:String}, ns_roles)",
                parameters={"org": org, "cid": cid, "ns": ns},
            ).result_rows[0][0]
        )

    def stored(ids: list[str]) -> set[str]:
        rows = ch_client.query(
            "SELECT consent_id FROM loom.delegation_consents"
            " WHERE org = {org:String} AND consent_id IN {ids:Array(String)}",
            parameters={"org": org, "ids": ids},
        ).result_rows
        return {r[0] for r in rows}

    async def revoked(cid: str) -> bool:
        async with _in_process.stores():
            return await revocation.revoked_outright(cid)

    async with Agent(
        org=org, namespace=ns, agent="seeder", base_url=admin_agent.transport._base_url
    ) as a:  # the namespace exists: it holds a row
        await a.memory.set("k1", "a row of the namespace", memory_type="semantic")
    users = await given(user, [admin_agent.namespace])
    named = await given(other, [admin_agent.namespace])
    assert await given(other, [admin_agent.namespace, ns]) == named  # a renewal that widens
    kept = await given(f"cy-{tag}", [admin_agent.namespace])
    narrowed = await given(f"di-{tag}", [admin_agent.namespace, ns])
    assert await given(f"di-{tag}", [admin_agent.namespace]) == narrowed  # one that narrows
    assert stored([users, named, kept]) == {users, named, kept}

    by_user = await admin_agent.erasure.request_user_id(user, requester="ops@example.com")
    assert by_user["status"] == "completed"
    _withheld(by_user)
    steps, _ = _kept(ch_client, by_user["erasure_id"])
    assert steps["delegation_consents.delete"]["rows_affected"] >= 1
    assert stored([users]) == set() and await revoked(users)

    by_ns = await admin_agent.erasure.request_namespace(ns, requester="ops@example.com")
    assert by_ns["status"] == "completed"
    assert stored([named]) == set() and await revoked(named)
    async with _in_process.stores():
        assert await consent.live(org, bot, other) is None
    assert stored([kept]) == {kept} and not await revoked(kept)
    assert not await revoked(narrowed) and naming(narrowed) == 0
    async with _in_process.stores():
        still = await consent.live(org, bot, f"di-{tag}")
    assert still is not None and still.consent_id == narrowed
    assert still.namespaces == (admin_agent.namespace,)


# ============================================================
# the index table for document vectors
# ============================================================


@pytest.fixture
async def index_admin(control_plane_url: str, mint_test_token):
    """An org admin of a fresh org, so the index rows a test leaves are the session
    purge's."""
    from loom import Agent

    from tests.integration._resources import unique_org

    org = unique_org("erase-idx")
    tok = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    async with Agent(
        org=org,
        namespace="admin",
        agent="platform-admin",
        base_url=control_plane_url,
        api_key=tok,
    ) as a:
        yield a


def _index_rows(ch_client, org: str) -> dict[tuple[str, str], int]:
    from tests.integration._chunk_vectors import COUNT_BY_NAMESPACE_AND_USER

    rows = ch_client.query(COUNT_BY_NAMESPACE_AND_USER, parameters={"org": org}).result_rows
    return {(str(ns), str(uid)): int(n) for ns, uid, n in rows}


def _fill_index(ch_client, org: str, namespace: str, user_id: str, n: int) -> None:
    from tests.integration._chunk_vectors import INSERT_VECTORS, vectors

    ch_client.command(INSERT_VECTORS, parameters=vectors(org, namespace, user_id, n))


@pytest.mark.asyncio
async def test_user_id_erasure_drops_the_index_of_each_namespace_that_holds_the_user(
    index_admin, ch_client
) -> None:
    """The index rows of the user leave, with the rest of each namespace's index that
    held one; a namespace without the user keeps its index, and the census passes."""
    org = index_admin.org
    _fill_index(ch_client, org, "shared", "alice", 3)
    _fill_index(ch_client, org, "shared", "bob", 2)
    _fill_index(ch_client, org, "bobs", "bob", 4)

    result = await index_admin.erasure.request_user_id("alice", requester="ops@example.com")
    assert result["status"] == "completed", result
    _withheld(result)
    steps, census = _kept(ch_client, result["erasure_id"])
    assert steps["chunk_vectors.drop"]["rows_affected"] == 5
    assert census["loom.chunk_vectors"] == 0
    assert set(census.values()) == {0}
    assert _index_rows(ch_client, org) == {("bobs", "bob"): 4}


@pytest.mark.asyncio
async def test_namespace_erasure_drops_its_index_and_leaves_the_other_namespaces(
    index_admin, ch_client
) -> None:
    org = index_admin.org
    _fill_index(ch_client, org, "erase-me", "alice", 3)
    _fill_index(ch_client, org, "erase-me", "bob", 2)
    _fill_index(ch_client, org, "keep-me", "alice", 4)

    result = await index_admin.erasure.request_namespace("erase-me", requester="ops@example.com")
    assert result["status"] == "completed", result
    _withheld(result)
    steps, census = _kept(ch_client, result["erasure_id"])
    assert steps["chunk_vectors.drop"]["rows_affected"] == 5
    assert census["loom.chunk_vectors"] == 0
    assert _index_rows(ch_client, org) == {("keep-me", "alice"): 4}


@pytest.mark.asyncio
async def test_a_reporter_s_erasure_removes_the_draft_of_their_report(
    control_plane_url: str, mint_test_token, ch_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One person files three missing-knowledge reports and the curator's pass drafts an
    answer to each from a shared document: one draft waits, one is rejected and one is
    accepted. Fails when the reporter's erasure leaves the waiting draft, leaves the
    text of a decided one, completes with residue, or removes the accepted fact, which
    is its reviewer's write."""
    import httpx

    from server.core.ch import get_client
    from server.memory.app import curator_questions
    from server.memory.domain.definitions import CURATOR_DRAFT_KIND
    from server.memory.workers import curator as worker
    from server.tasks.domain.session_runs import PASS_AGENT
    from tests.integration import _knowledge_reports
    from tests.integration._curator import _Org
    from tests.integration.test_curator_pass import (
        CASES,
        _ByReport,
        _drafting,
        _held_drafts,
        _report,
        _scripted,
    )

    cases = CASES[:3]
    model = _ByReport({case["problem"]: _scripted(case) for case in cases})
    _drafting(monkeypatch, model)
    ch = get_client()
    await ch.connect()
    try:
        async with httpx.AsyncClient(base_url=control_plane_url, timeout=300) as client:
            org = _Org(client, mint_test_token)
            team = await org.namespace("assist")
            for case in cases:
                await org.call("knowledge.add", namespace=team, **case["document"])
            reporter = f"rita-{uuid.uuid4().hex[:6]}"
            rita = mint_test_token(
                org=org.org,
                namespaces=[team],
                roles=["writer"],
                subject=reporter,
                is_service_account=False,
            )
            waiting, rejected, accepted = [
                await _report(org, team, case["problem"], rita) for case in cases
            ]
            filed_by = await _knowledge_reports.held(ch_client, org.org, "reporter", team)
            assert filed_by == [(reporter,)] * len(cases)

            assert (await worker.run_pass())["failed"] == 0
            drafts = {row[3]: row for row in await _held_drafts(ch_client, org, team)}
            assert set(drafts) == {f"report:{r}" for r in (waiting, rejected, accepted)}
            assert {row[1] for row in drafts.values()} == {"pending"}

            # A person who administers the namespace decides two of the three.
            alice = mint_test_token(
                org=org.org,
                namespaces=[team],
                roles=["admin"],
                subject="alice",
                is_service_account=False,
            )

            async def review(report: str, **decision: object) -> None:
                r = await client.post(
                    "/v1/learnings.review",
                    json={
                        "org": org.org,
                        "namespace": team,
                        "candidate_id": drafts[f"report:{report}"][0],
                        **decision,
                    },
                    headers={"Authorization": f"Bearer {alice}"},
                )
                assert r.status_code == 200, r.text[:400]

            listed = await client.post(
                "/v1/learnings.list",
                json={"org": org.org, "namespace": team},
                headers={"Authorization": f"Bearer {alice}"},
            )
            sha = {r["source_resource_id"]: r["content_sha256"] for r in listed.json()["rows"]}
            await review(rejected, decision="reject", reason="The page is out of date.")
            await review(accepted, decision="promote", approved_sha256=sha[f"report:{accepted}"])
            key = curator_questions.report_draft_key(accepted)
            fact = await org.call("memory.get", namespace=team, agent=PASS_AGENT, memory_key=key)
            assert fact["value"] == cases[2]["scripted"]["value"]

            # A run that finds rows behind a step names them as residue and is run again.
            for _ in range(5):
                result = await org.call(
                    "erasure.request",
                    scope_type="user_id",
                    scope_value=reporter,
                    requester="ops@example.com",
                )
                if result["status"] == "completed":
                    break
            assert result["status"] == "completed", result
            _withheld(result)
            _, census = _kept(ch_client, result["erasure_id"])
            assert census["loom.learnings_queue"] == 0
            assert census["loom.knowledge_reports"] == 0

            assert await _knowledge_reports.held(ch_client, org.org, "report_id", team) == []
            # The waiting draft left with its report; a decided one keeps its decision
            # and holds no text.
            left = {
                row[3]: (row[1], row[2], row[6]) for row in await _held_drafts(ch_client, org, team)
            }
            assert left == {
                f"report:{rejected}": ("rejected", CURATOR_DRAFT_KIND, ""),
                f"report:{accepted}": ("promoted", CURATOR_DRAFT_KIND, ""),
            }
            # The accepted fact is its reviewer's write: it is served as before.
            kept = await org.call("memory.get", namespace=team, agent=PASS_AGENT, memory_key=key)
            assert (kept["value"], kept["content_sha256"]) == (
                fact["value"],
                fact["content_sha256"],
            )
    finally:
        await ch.disconnect()


# ============================================================
# session erasure
# ============================================================


def _session_rows(ch_client, ns: str) -> dict[str, int]:
    """Live rows of each session of `ns` in the conversation and evidence tables."""
    found: dict[str, int] = {}
    for table, column in (("conversations", "thread_id"), ("memory_evidence", "session_id")):
        for sid, n in ch_client.query(
            f"SELECT {column}, count() FROM loom.{table}"
            " WHERE org = 'erasure-test-org' AND namespace = {ns:String} GROUP BY 1",
            parameters={"ns": ns},
        ).result_rows:
            found[f"{table}:{sid}"] = int(n)
    return found


@pytest.mark.asyncio
async def test_a_session_erasure_removes_one_session_and_keeps_its_facts(
    admin_agent, ch_client
) -> None:
    """The session's turns and evidence go, its census counts nothing left; another
    session of the namespace and the memories already extracted stay."""
    from datetime import UTC, datetime

    ns = admin_agent.namespace
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    for sid in ("s1", "s2"):
        ch_client.insert(
            "loom.conversations",
            [["erasure-test-org", ns, "a", sid, f"m-{sid}", "user", f"turn of {sid}", now]],
            column_names=[
                "org",
                "namespace",
                "agent",
                "thread_id",
                "msg_id",
                "role",
                "content",
                "ts",
            ],
        )
        ch_client.insert(
            "loom.memory_evidence",
            [[uuid.uuid4(), "erasure-test-org", ns, "a", sid, f"said in {sid}", "0" * 64]],
            column_names=[
                "evidence_id",
                "org",
                "namespace",
                "agent",
                "session_id",
                "content",
                "content_sha256",
            ],
        )
    await admin_agent.memory.set("fact", {"likes": "tea"}, memory_type="semantic")
    out = await admin_agent.transport.post(
        "/v1/erasure.request",
        {
            "org": "erasure-test-org",
            "scope_type": "session",
            "scope_value": json.dumps({"namespace": ns, "session_id": "s1"}),
            "requester": "ops@example.com",
        },
    )
    assert out["status"] == "completed", out
    # A session erasure's receipt holds no count for any reader.
    _withheld(out)
    assert out["residue_count"] == 0 and out["verified_at"]
    # The Postgres authority's own steps run under that authority only.
    named = (
        "pg_cell_jobs.delete",
        "pg_threads.delete",
        "pg_conversation_states.delete",
        "conversations.tombstone",
        "class_vectors.drop_conversations",
        "memory_chunks.tombstone",
        "raw_evidence.delete",
        "link_suggestions.delete",
        "change_requests.delete",
        "run_ledger.delete",
        "run_reads.delete",
        "pg_run_reads.delete",
        "pg_run_read_items.delete",
        "instance_transfers.drop",
    )
    ran = [name for name, _ in saga_steps.authority_steps(tuple((n, None) for n in named))]
    assert [s["step"] for s in out["steps"]] == [*ran, "verify.residue"]
    assert _session_rows(ch_client, ns) == {"conversations:s2": 1, "memory_evidence:s2": 1}
    assert (await admin_agent.memory.get("fact"))["value"] == {"likes": "tea"}


# ============================================================
# a person's entity rows
# ============================================================


@pytest.mark.asyncio
async def test_a_user_erasure_removes_the_entity_record_of_their_email_and_its_mentions(
    mint_test_token, ch_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person kind's record in `eng` holds the user's email, and a document in `pub`
    mentions it. Over HTTP the user's erasure completes with a zero census, and its entity
    step deletes the record and both rows of the mention link: the resolution a fetch of
    the document makes of the mention finds no record, and no link names the person's
    address. Another person's record stays."""
    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo
    from server.memory.app import entity_read
    from server.memory.domain.entity_kinds import address_of
    from server.operations.base import Role
    from tests.integration import _in_process
    from tests.integration._entity_person import (
        DOC,
        KIND,
        mention,
        open_entity_writes,
        put,
        register,
    )
    from tests.integration._resources import unique_org

    open_entity_writes(monkeypatch)
    org = unique_org("erase-entity-person")
    ada = f"ada-{uuid.uuid4().hex[:6]}@example.com"
    record = address_of(KIND, "ada")
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    reader = AuthInfo(
        subject="ana", org=org, namespaces=("*",), roles=(Role.VIEWER,), is_service_account=False
    )

    async def resolved() -> entity_read.Resolution:
        held = current_auth_var.set(reader)
        try:
            (got,) = await entity_read.resolve_links(
                org, [entity_read.MentionRef(record, "pub", DOC)]
            )
        finally:
            current_auth_var.reset(held)
        return got

    def named(table: str, column: str) -> int:
        return int(
            ch_client.query(
                f"SELECT count() FROM {table} WHERE org = {{org:String}} AND {column} = {{a:String}}",
                parameters={"org": org, "a": record},
            ).result_rows[0][0]
        )

    register(ch_client, org, "eng")
    async with _in_process.served(monkeypatch) as client:
        await put(org, "eng", "catalog:hr/list", "ada", email=[ada])
        await put(org, "eng", "catalog:hr/list", "bea", email=["bea@example.com"])
        await mention(org, "pub", "ada")
        assert (await resolved()).targets == (record,)
        r = await client.post(
            "/v1/erasure.request",
            json={
                "org": org,
                "scope_type": "user_id",
                "scope_value": ada,
                "requester": "ops@example.com",
            },
            headers={"Authorization": f"Bearer {admin}"},
            timeout=300.0,
        )
        assert r.status_code == 200, r.text[:500]
        result = r.json()
        assert result["status"] == "completed", result
        _withheld(result)
        steps, census = _kept(ch_client, result["erasure_id"])
        assert {t: n for t, n in census.items() if n} == {}
        assert steps["entity.erase_person"]["rows_affected"] >= 3
        assert await resolved() == entity_read.UNRESOLVED
    assert named("loom.item_links", "to_address") == 0
    assert named("loom.item_link_ends", "end_address") == 0
    keys = ch_client.query(
        "SELECT DISTINCT key FROM loom.entity_records WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    assert [k for (k,) in keys] == ["bea"]
