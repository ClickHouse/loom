"""A user erasure on the real schema leaves no erased person named as the holder of a lock
on another writer's memory, as who settled a conflict over it, or as the writer of a
version of a memory not their own: those read `human:<erased>`, on the row and in its
history, the lock still refuses the writes it refused, and an admin still releases it. A
memory not their own is one another person wrote first, such as a decision the person
corrected, or revised after them, also while that revision's delivery to ClickHouse is
still owed under the Postgres authority. A memory whose first and current versions the
user, or a token they made, wrote keeps their name and is listed in
`memories_written_left`. Under the Postgres authority the heads and journal rows are
rewritten too, a journal row's writer column with its payload.

Written and read over HTTP; the stored rows are read in-process. Runs under both
authorities (the `integration-postgres` job names the file). Skips without LOOM_BASE_URL
and LOOM_CH_HOST.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration._eventually import acl_change_adopted, wait_until
from tests.integration._resources import unique_org

AGENT = "planner"
ANA, BO = "ana@loom.test", "bo@loom.test"
DECISION = {
    "agent": AGENT,
    "category": "deploy",
    "scenario": "which runner image the deploy job uses",
    "reasoning": "The runner image drifted twice this month.",
    "alternatives": ["float on the latest tag"],
}


class _Team:
    """Ana and Bo, writers of one namespace, and an org admin, each a person's token minted
    by `mint` (the `mint_test_token` fixture)."""

    def __init__(self, url: str, label: str, mint: Callable[..., str]) -> None:
        self.url = url
        self.org, self.ns = unique_org(label), f"pr-{uuid.uuid4().hex[:8]}"

        def person(subject: str, roles: list[str], namespaces: list[str]) -> str:
            return mint(
                org=self.org,
                subject=subject,
                roles=roles,
                namespaces=namespaces,
                is_service_account=False,
            )

        self.tokens = {s: person(s, ["writer"], [self.ns]) for s in (ANA, BO)}
        self.tokens["admin"] = person("ops@loom.test", ["org_admin", "admin", "writer"], ["*"])
        self.decision = ""  # the key of the decision Ana records and Bo corrects

    def post(self, op: str, who: str, timeout: float = 120.0, **body: Any) -> httpx.Response:
        with httpx.Client(base_url=self.url, timeout=timeout) as c:
            return c.post(
                f"/v1/{op}",
                json={"org": self.org, "namespace": self.ns, **body},
                headers={"Authorization": f"Bearer {self.tokens[who]}"},
            )

    def call(self, op: str, who: str, **body: Any) -> dict[str, Any]:
        r = self.post(op, who, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    def set(self, who: str, key: str, value: str) -> dict[str, Any]:
        return self.call(
            "memory.set",
            who,
            agent=AGENT,
            memory_key=key,
            value=value,
            memory_type="semantic",
            classify=False,
        )

    def get(self, key: str) -> dict[str, Any]:
        got = self.call("memory.get", ANA, agent=AGENT, memory_key=key)
        assert got["found"], got
        return got

    def history(self, key: str) -> list[dict[str, Any]]:
        out = self.call("memory.history", ANA, agent=AGENT, memory_key=key)
        return list(out["rows"])

    def written(self) -> dict[str, str]:
        """Bo locks Ana's `deploy_window`, writes `runner` before Ana revises it, corrects
        the decision Ana recorded, and writes `bo_note` alone under his own account. The
        memory ids, by key."""
        ids = {"deploy_window": self.set(ANA, "deploy_window", "Tue and Thu only")["memory_id"]}
        locked = self.call(
            "memory.lock",
            BO,
            agent=AGENT,
            memory_key="deploy_window",
            mode="read_only",
            reason="release freeze",
        )
        assert locked["locked_by"] == f"human:{BO}", locked
        ids["runner"] = self.set(BO, "runner", "Runners use ubuntu-22.04.")["memory_id"]
        self.set(ANA, "runner", "Runners use ubuntu-24.04.")
        ids["bo_note"] = self.set(BO, "bo_note", "The cache key holds the lockfile hash.")[
            "memory_id"
        ]
        recorded = self.call("decision.record", ANA, **DECISION, outcome="We pin 22.04.")
        decision = self.get(recorded["memory_key"])
        fixed = self.call(
            "decision.review",
            BO,
            memory_id=decision["memory_id"],
            action="correct",
            if_match_sha256=decision["content_sha256"],
            fields={"outcome": "We pin 24.04."},
        )
        assert fixed["changed"], fixed
        # The correction is the decision's current version, written by Bo.
        corrected = self.get(recorded["memory_key"])
        assert corrected["actor"] == f"human:{BO}", corrected
        self.decision = recorded["memory_key"]
        ids["decision"] = decision["memory_id"]
        return ids

    def erase(self, user_id: str) -> dict[str, Any]:
        """The user's erasure across the org, requested by the org admin, run to completion."""
        with httpx.Client(base_url=self.url, timeout=600.0) as c:
            r = c.post(
                "/v1/erasure.request",
                json={
                    "org": self.org,
                    "scope_type": "user_id",
                    "scope_value": user_id,
                    "requester": "ops",
                },
                headers={"Authorization": f"Bearer {self.tokens['admin']}"},
            )
        assert r.status_code == 200, r.text[:400]
        out = dict(r.json())
        assert out["status"] == "completed", r.text[:2000]
        return out


def _published(ch_client: Any, team: _Team, ids: dict[str, str], versions: int = 7) -> None:
    """Wait until ClickHouse's history holds the `versions` written of `ids`: under the
    Postgres authority the lanes send them after the commit."""

    def held() -> bool:
        rows = ch_client.query(
            "SELECT count() FROM loom.memory_versions WHERE org = {org:String} "
            "AND namespace = {ns:String} AND toString(memory_id) IN {ids:Array(String)}",
            parameters={"org": team.org, "ns": team.ns, "ids": list(ids.values())},
        ).result_rows
        return int(rows[0][0]) >= versions

    wait_until(held, max_wait=60.0, description="the versions in ClickHouse's history")


def _clickhouse_principals(ch_client: Any, team: _Team) -> dict[str, set[tuple[str, str]]]:
    """Each memory's (writer, lock holder) pairs across its ClickHouse rows and history."""
    out: dict[str, set[tuple[str, str]]] = {}
    for table in ("loom.memory", "loom.memory_versions"):
        rows = ch_client.query(
            f"SELECT memory_key, actor, locked_by FROM {table} "
            "WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": team.org, "ns": team.ns},
        ).result_rows
        for key, actor, locked_by in rows:
            out.setdefault(key, set()).add((actor, locked_by))
    return out


def test_a_user_erasure_rewrites_their_lock_and_their_writes_of_others_memories(
    control_plane_url: str, ch_client: Any, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a user erasure leaves the erased person as the holder of a lock on another
    writer's memory or as the writer of a version of a memory not their own, on the row or
    in its history: one another person revised after them, or a decision another person
    recorded whose current version is the person's correction; when it releases the lock
    or changes its mode or reason; when it rewrites the other person's versions, or the
    person's own memory or leaves it out of `memories_written_left`."""
    team = _Team(control_plane_url, "erasure-principals", mint_test_token)
    ids = team.written()
    # The lock's version, two of runner and of the decision, one of each other.
    _published(ch_client, team, ids, versions=7)

    out = team.erase(BO)
    assert out["memories_written_left"] == [{"namespace": team.ns, "memories": 1}], out

    locked = team.get("deploy_window")
    assert (locked["lock_mode"], locked["lock_reason"]) == ("read_only", "release freeze")
    assert locked["locked_by"] == "human:<erased>", locked
    assert BO not in str(locked), locked
    # The lock still refuses Ana's write, and an admin still releases it.
    r = team.post(
        "memory.set",
        ANA,
        agent=AGENT,
        memory_key="deploy_window",
        value="Fridays too",
        memory_type="semantic",
        classify=False,
    )
    assert r.status_code == 423 and r.json()["detail"]["code"] == "LOCKED", r.text

    runner = team.history("runner")
    assert {row["actor"] for row in runner} == {"human:<erased>", f"human:{ANA}"}, runner
    assert BO not in str(runner) and BO not in str(team.get("runner"))
    own = team.history("bo_note")
    assert own and {row["actor"] for row in own} == {f"human:{BO}"}, own
    # The decision Ana recorded and Bo corrected: his correction, its current version,
    # reads `<erased>`, and Ana's version stays hers.
    decision = team.get(team.decision)
    assert decision["actor"] == "human:<erased>" and BO not in str(decision), decision
    assert "We pin 24.04" in decision["value"], decision["value"]
    corrected = team.history(team.decision)
    assert {row["actor"] for row in corrected} == {"human:<erased>", f"human:{ANA}"}, corrected

    stored = _clickhouse_principals(ch_client, team)
    for key in ("deploy_window", "runner", team.decision):
        assert BO not in str(stored[key]), stored
    assert ("human:<erased>", "") in stored["runner"], stored
    assert {a for a, _ in stored[team.decision]} == {"human:<erased>", f"human:{ANA}"}, stored
    assert {a for a, _ in stored["bo_note"]} == {f"human:{BO}"}, stored

    released = team.call("memory.unlock", "admin", agent=AGENT, memory_key="deploy_window")
    assert released["unlocked"] and released["previous_mode"] == "read_only", released
    team.set(ANA, "deploy_window", "Fridays too")


def test_a_memory_the_person_and_a_token_they_made_wrote_keeps_their_name(
    control_plane_url: str, ch_client: Any, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a user erasure rewrites the person's versions of a memory whose first or
    current version a token they made wrote and whose other end they wrote, or leaves it
    out of `memories_written_left`, which counts such a memory theirs by its head: under
    the Postgres authority too, where a head the token wrote names no spelling of the
    person."""
    team = _Team(control_plane_url, "erasure-principals-token", mint_test_token)
    # A token is delegated from its maker's live grant on each namespace it names.
    team.call("grants.create", "admin", subject=BO, role="writer")
    acl_change_adopted()
    made = team.call(
        "me/service_accounts.create", BO, name="bo-agent", namespaces=[team.ns], role="writer"
    )
    team.tokens["bo-agent"] = str(made["token"])
    agent = f"process:{made['sa_subject']}"
    ids = {"agent_first": team.set("bo-agent", "agent_first", "The nightly job runs at 2.")}
    team.set(BO, "agent_first", "The nightly job runs at 3.")
    ids["bo_first"] = team.set(BO, "bo_first", "Builds cache the toolchain.")
    team.set("bo-agent", "bo_first", "Builds cache the toolchain and the lockfile.")
    assert team.get("bo_first")["actor"] == agent, team.get("bo_first")
    _published(ch_client, team, {k: w["memory_id"] for k, w in ids.items()}, versions=4)

    out = team.erase(BO)
    assert out["memories_written_left"] == [{"namespace": team.ns, "memories": 2}], out
    writers = {agent, f"human:{BO}"}
    stored = _clickhouse_principals(ch_client, team)
    for key in ids:
        assert {row["actor"] for row in team.history(key)} == writers, team.history(key)
        assert {a for a, _ in stored[key]} == writers, stored


def _server_authority(url: str) -> str:
    """`postgres` or `clickhouse`: the authority of the server under test (`/v1/health`)."""
    with httpx.Client(base_url=url, timeout=10.0) as c:
        return str(c.get("/v1/health").json().get("storage_authority"))


@pytest.mark.asyncio
async def test_a_user_erasure_rewrites_the_postgres_heads_and_journal_rows_naming_them(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Under the Postgres authority: fails when a user erasure leaves the erased person as
    the lock holder of a head or journal row, or as the writer of a head or journal row of
    a memory not their own, in its payload or its writer column; or when it rewrites the
    other person's rows or those of the person's own memory, or the lock's mode and
    time."""
    from uuid import UUID

    from server.core import pg

    if _server_authority(control_plane_url) != "postgres":
        pytest.skip("the Postgres authority's heads and journal")
    assert pg.enabled(), "the pytest process needs the server's Postgres"
    team = _Team(control_plane_url, "erasure-principals-pg", mint_test_token)
    ids = {k: UUID(v) for k, v in team.written().items()}
    heads = (
        "SELECT row->>'actor' AS actor, row->>'locked_by' AS locked_by, "
        "row->>'lock_mode' AS mode, row->>'locked_at' AS at FROM loom.memory_current "
        "WHERE org = $1 AND memory_id = $2"
    )
    journal = (
        "SELECT version, actor AS writer, payload->'row'->>'actor' AS actor, "
        "payload->'row'->>'locked_by' AS locked_by FROM loom.memory_journal "
        "WHERE org = $1 AND memory_id = $2 ORDER BY version"
    )
    async with pg.connection() as conn:
        lock = dict(await conn.fetchrow(heads, team.org, ids["deploy_window"]))
    assert lock["locked_by"] == f"human:{BO}" and lock["mode"] == "read_only", lock

    team.erase(BO)
    async with pg.connection() as conn:
        head = dict(await conn.fetchrow(heads, team.org, ids["deploy_window"]))
        rows = {
            k: [dict(r) for r in await conn.fetch(journal, team.org, m)] for k, m in ids.items()
        }
        own_head = dict(await conn.fetchrow(heads, team.org, ids["bo_note"]))
    assert head == {**lock, "locked_by": "human:<erased>"}, head
    assert own_head["actor"] == f"human:{BO}", own_head
    assert rows["bo_note"] and all(
        (r["writer"], r["actor"]) == (f"human:{BO}", f"human:{BO}") for r in rows["bo_note"]
    ), rows
    for key in ("deploy_window", "runner", "decision"):
        assert rows[key] and BO not in str(rows[key]), rows
    first = rows["runner"][0]
    assert (first["writer"], first["actor"]) == ("human:<erased>", "human:<erased>"), rows
    # The decision's head is Bo's correction, its first revision Ana's record.
    async with pg.connection() as conn:
        corrected = dict(await conn.fetchrow(heads, team.org, ids["decision"]))
    assert corrected["actor"] == "human:<erased>", corrected
    recorded = rows["decision"][0]
    assert (recorded["writer"], recorded["actor"]) == (f"human:{ANA}", f"human:{ANA}"), rows
    assert {(r["writer"], r["actor"]) for r in rows["decision"][1:]} >= {
        ("human:<erased>", "human:<erased>")
    }, rows


def _traces(ch_client: Any, team: _Team, key: str) -> list[str]:
    """The source traces of `key`'s versions in ClickHouse's history."""
    rows = ch_client.query(
        "SELECT source_trace FROM loom.memory_versions WHERE org = {org:String} "
        "AND namespace = {ns:String} AND memory_key = {key:String} ORDER BY version",
        parameters={"org": team.org, "ns": team.ns, "key": key},
    ).result_rows
    return [str(r[0]) for r in rows]


# The `resolve:` marker `conflicts.resolve` adds to the retired row's source trace, naming
# Bo as who settled the conflict as the request typed him, with no kind, after a reason of
# two lines whose first ends in his name, before and after his erasure.
_REASON = f"newer wording, as asked by:{BO}\nkept the longer text"
_RESOLVED = f"resolve:revise:{_REASON}:"
_MARKER, _ERASED_MARKER = f"{_RESOLVED}{BO}", f"{_RESOLVED}<erased>"


def _check_marker(traces: list[str]) -> None:
    """Some of `traces` end in the marker with `<erased>` in place of Bo, and no trace names
    him past the reason it keeps."""
    assert any(t.endswith(_ERASED_MARKER) for t in traces), traces
    assert BO not in str([t.replace(_RESOLVED, "") for t in traces]), traces


def _settled_by_bo(url: str, ch_client: Any, label: str, mint: Callable[..., str]) -> _Team:
    """Ana's two near-duplicate `style` memories, their conflict settled by the admin in
    Bo's name, once ClickHouse's history holds the retired row's marker."""
    team = _Team(url, label, mint)
    team.call(
        "namespace.register", "admin", agent=AGENT, owner_email="ops", conflict_threshold=0.60
    )
    first = "Always use 2-space indentation"
    team.set(ANA, "style", first)
    # The fake n-gram embedder's distance for these two texts is within 0.60
    # (test_memory_conflicts uses the same pair).
    wait_until(
        lambda: "style" in team.post("memory.search", ANA, agent=AGENT, query=first).text,
        max_wait=30,
        description="the first write's embedding",
    )
    kept = team.set(ANA, "style_v2", first + " throughout the project")["memory_id"]
    wait_until(
        lambda: len(team.call("conflicts.list", "admin", agent=AGENT)["rows"]) == 2,
        max_wait=30,
        description="both rows flagged conflicted",
    )
    resolved = team.call(
        "conflicts.resolve",
        "admin",
        memory_id=kept,
        decision="revise",
        reason=_REASON,
        resolved_by=BO,
    )
    assert resolved["resolved"], resolved
    wait_until(
        lambda: any(t.endswith(_MARKER) for t in _traces(ch_client, team, "style")),
        max_wait=60,
        description="the retired row's marker in ClickHouse's history",
    )
    return team


def test_a_user_erasure_rewrites_them_where_a_conflict_decision_names_them(
    control_plane_url: str, ch_client: Any, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a user erasure leaves the erased person in the `resolve:` marker a
    conflict decision settled in their name adds to the retired row's source trace in
    ClickHouse's history, the name typed without a kind after a reason of two lines whose
    first ends in that name, or when it changes the rest of the marker, the reason
    included."""
    team = _settled_by_bo(
        control_plane_url, ch_client, "erasure-principals-resolve", mint_test_token
    )
    team.erase(BO)
    _check_marker(_traces(ch_client, team, "style"))


@pytest.mark.asyncio
async def test_a_user_erasure_rewrites_them_in_the_postgres_rows_a_conflict_decision_names(
    control_plane_url: str, ch_client: Any, mint_test_token: Callable[..., str]
) -> None:
    """Under the Postgres authority: fails when a user erasure leaves the erased person in
    the `resolve:` marker of a conflict decision settled in their name on the retired
    memory's head or on its journal rows, each checked apart, or when it changes the rest
    of the marker."""
    from server.core import pg

    if _server_authority(control_plane_url) != "postgres":
        pytest.skip("the Postgres authority's heads and journal")
    assert pg.enabled(), "the pytest process needs the server's Postgres"
    team = _settled_by_bo(
        control_plane_url, ch_client, "erasure-principals-resolve-pg", mint_test_token
    )
    team.erase(BO)
    async with pg.connection() as conn:
        # `memory_key` is a typed column of both tables, which a payload's row leaves out.
        heads = await conn.fetch(
            "SELECT row->>'source_trace' AS t FROM loom.memory_current "
            "WHERE org = $1 AND memory_key = 'style'",
            team.org,
        )
        journal = await conn.fetch(
            "SELECT payload->'row'->>'source_trace' AS t FROM loom.memory_journal "
            "WHERE org = $1 AND memory_key = 'style'",
            team.org,
        )
    _check_marker([str(r["t"]) for r in heads])
    _check_marker([str(r["t"]) for r in journal])


@pytest.mark.asyncio
async def test_a_revision_whose_delivery_is_owed_makes_the_memory_another_writers(
    control_plane_url: str, ch_client: Any, mint_test_token: Callable[..., str]
) -> None:
    """Under the Postgres authority: fails when a user erasure reads whose memory it is
    from ClickHouse while a later revision by another writer is committed and its delivery
    is still owed: ClickHouse's head is then the person's version, which would keep their
    name, though the memory is the other writer's."""
    from server.core import pg
    from server.core.ch import get_client
    from server.memory.store import pg_memory, pg_publish, rows

    if _server_authority(control_plane_url) != "postgres":
        pytest.skip("the Postgres authority's deliveries")
    assert pg.enabled(), "the pytest process needs the server's Postgres"
    team = _Team(control_plane_url, "erasure-principals-owed", mint_test_token)
    wrote = team.set(BO, "runner", "Runners use ubuntu-22.04.")
    _published(ch_client, team, {"runner": wrote["memory_id"]}, versions=1)
    ch = get_client()
    await ch.connect()
    try:
        async with pg.connection() as conn:
            from server.memory.domain.head_row import TYPED_HEAD_FIELDS
            from server.memory.domain.sealed_memory import key_sql

            stored = await conn.fetchrow(
                f"SELECT {', '.join(TYPED_HEAD_FIELDS)}, row, {key_sql('c')} AS content_key "
                "FROM loom.memory_current c "
                "WHERE org = $1 AND namespace = $2 AND memory_key = 'runner'",
                team.org,
                team.ns,
            )
        head = rows._hydrate(pg_memory.decode_head(dict(stored)))
        # Ana's revision, committed here and its delivery held past the erasure. It is
        # committed under the writer's lease, which no lane takes before the hold below: a
        # plain commit is due within 50 ms, and a lane could publish it first.
        revised = rows.build_memory_version_row(
            head, version=rows.version_over(head), actor=f"human:{ANA}"
        )
        await pg_publish.commit([revised], follow_ups=True)
        async with pg.connection() as conn:
            held = await conn.fetchval(
                "UPDATE loom.memory_deliveries SET lease_until = now() + interval '300 seconds' "
                "WHERE org = $1 AND namespace = $2 AND NOT settled AND seq = "
                "(SELECT max(seq) FROM loom.memory_journal WHERE org = $1 AND namespace = $2) "
                "RETURNING seq",
                team.org,
                team.ns,
            )
        assert held is not None, "the revision was delivered before its delivery was held"

        out = team.erase(BO)
        assert out["memories_written_left"] == [], out
        history = ch_client.query(
            "SELECT version, actor FROM loom.memory_versions WHERE org = {org:String} "
            "AND namespace = {ns:String} AND memory_key = 'runner' ORDER BY version",
            parameters={"org": team.org, "ns": team.ns},
        ).result_rows
        assert [a for _, a in history] == ["human:<erased>"], history
        async with pg.connection() as conn:
            journal = await conn.fetch(
                "SELECT actor, payload->'row'->>'actor' AS written FROM loom.memory_journal "
                "WHERE org = $1 AND namespace = $2 ORDER BY version",
                team.org,
                team.ns,
            )
        assert [(r["actor"], r["written"]) for r in journal] == [
            ("human:<erased>", "human:<erased>"),
            (f"human:{ANA}", f"human:{ANA}"),
        ], journal
    finally:
        async with pg.connection() as conn:
            # The revision's delivery released to the next claim.
            await conn.execute(
                "UPDATE loom.memory_deliveries SET lease_until = now() "
                "WHERE org = $1 AND NOT settled",
                team.org,
            )
        await ch.disconnect()
        await pg.close_pool()
