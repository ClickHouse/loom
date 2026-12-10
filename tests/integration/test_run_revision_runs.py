"""run.revision_runs: the revisions of one item that reads were served, with the reads,
runs and readers of each.

A memory written twice lists two revisions with the reads made of each; a replaced
document and a published skill list theirs by revision number. A look from an
inspecting client is not counted, an MCP session's own run counts apart from a run, and
a read retried under one run is one run and two reads. An item past its pair cap says
so and gives no total, an erased reader's reads leave the answer, an item never served
and one that does not exist answer alike, and a narrowed token is refused. Both reads
take the item's range of the record and no more.

Each revision also shows the runs that read it: the ones whose row the call may read,
with their grades and whether they reported relying on the item, and one count for the
runs it cannot show. The run rows are read in the namespaces the call names and may
read, and in no other.
"""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from tests.integration._eventually import eventually, wait_until  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402
from tests.integration._skills import Space, folder  # noqa: E402
from tests.integration.test_mcp_session_run_scope import _op  # noqa: E402

KEY = "metric/active-users"
FIRST = "Accounts that logged in within 30 days"
SECOND = "Accounts that logged in within 28 days"
_COLUMNS = [
    "ts",
    "org",
    "namespace",
    "kind",
    "item_key",
    "version",
    "content_sha256",
    "operation",
    "run_id",
    "actor",
    "user_id",
]


class _Team:
    """A fresh org with one namespace and a writer's token."""

    def __init__(self, base: str, mint: Any, label: str) -> None:
        self.base, self.org = base, unique_org(label)
        self.ns = f"team-metrics-{uuid.uuid4().hex[:6]}"
        self.subject = f"sa:analyst-{uuid.uuid4().hex[:6]}"
        self.mint = mint
        self.token = mint(
            org=self.org, namespaces=[self.ns], roles=["writer"], subject=self.subject
        )
        self.scope = {"org": self.org, "namespace": self.ns}

    def post(self, op: str, *, run: str = "", token: str = "", **body: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {token or self.token}"}
        if run:
            headers["X-Loom-Run-Id"] = run
        with httpx.Client(base_url=self.base, timeout=60.0) as c:
            return c.post(f"/v1/{op}", json={**self.scope, **body}, headers=headers)

    def ok(self, op: str, **body: Any) -> dict[str, Any]:
        r = self.post(op, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
        return dict(r.json())

    def revisions(self, key: str = KEY, **body: Any) -> dict[str, Any]:
        return self.ok("run.revision_runs", key=key, **body)

    def served(self, ch: Any, key: str, count: int, kind: str = "memory") -> None:
        """Wait until the record holds `count` receipts of the item: a receipt is written
        after its answer."""

        def landed() -> bool:
            rows = ch.query(
                "SELECT count() FROM loom.read_receipts WHERE org = {org:String}"
                " AND namespace = {ns:String} AND kind = {kind:String} AND item_key = {key:String}",
                parameters={"org": self.org, "ns": self.ns, "kind": kind, "key": key},
            ).result_rows
            return int(rows[0][0]) >= count

        wait_until(landed, description=f"{count} receipts of {key} land")

    def store(self, ch: Any, rows: list[list[Any]]) -> None:
        ch.insert("loom.read_receipts", rows, column_names=_COLUMNS)

    def receipt(
        self,
        at: datetime,
        version: int,
        sha256: str = "",
        *,
        key: str = KEY,
        run: str = "-",
        actor: str = "sa:reader",
        user: str = "-",
    ) -> list[Any]:
        return [
            at,
            self.org,
            self.ns,
            "memory",
            key,
            version,
            sha256,
            "memory.get",
            run,
            actor,
            user,
        ]


@pytest.fixture
def team(control_plane_url: str, mint_test_token: Any) -> _Team:
    return _Team(control_plane_url, mint_test_token, "revision-runs")


def _this_second() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def test_two_revisions_of_a_definition_list_their_reads(team: _Team, ch_client: Any) -> None:
    """A definition is written, read under a run, corrected, and read under two more.
    Fails unless two revisions are listed, the newer served first, each with its
    version, its write time, its reads and its runs."""
    team.ok("memory.set", agent="w", memory_key=KEY, value=FIRST, memory_type="semantic")
    first = team.ok("memory.get", agent="w", memory_key=KEY, run="run-before")
    team.served(ch_client, KEY, 1)
    team.ok("memory.set", agent="w", memory_key=KEY, value=SECOND, memory_type="semantic")

    def corrected() -> dict[str, Any] | None:
        # A look, so the wait for the new revision adds no read to either.
        got = team.ok("memory.get", agent="w", memory_key=KEY, consumer="loom-ui")
        return got if got["version"] != first["version"] else None

    second = wait_until(corrected, description="the corrected definition reads back")
    for run in ("run-after-1", "run-after-2"):
        assert (
            team.ok("memory.get", agent="w", memory_key=KEY, run=run)["version"]
            == (second["version"])
        )

    def both() -> dict[str, Any] | None:
        answer = team.revisions()
        counted = sum(r["receipts"] for r in answer["revisions"])
        return answer if counted == 3 else None

    answer = wait_until(both, description="the three served reads are counted")

    assert (answer["found"], answer["kind"], answer["key"]) == (True, "memory", KEY)
    assert (answer["revisions_total"], answer["truncated"]) == (2, False)
    newer, older = answer["revisions"]
    assert (newer["versions"], older["versions"]) == (
        [str(second["version"])],
        [str(first["version"])],
    )
    assert (newer["receipts"], newer["runs"], older["receipts"], older["runs"]) == (2, 2, 1, 1)
    for revision, got in ((newer, second), (older, first)):
        written = datetime.fromisoformat(revision["written_at"])
        # A memory version is its row's write time in nanoseconds.
        assert written == datetime(1970, 1, 1, tzinfo=UTC) + timedelta(
            milliseconds=got["version"] // 10**6
        )
        assert (revision["comparable"], revision["revision_recorded"]) == (True, True)
        assert (revision["readers"], revision["session_runs"]) == (1, 0)
        assert revision["unlabelled_receipts"] == 0
        assert revision["first_served_at"] <= revision["last_served_at"]
        assert revision["statement"].startswith(f"Written {revision['written_at']}. ")
    # No run was opened under these labels, so no row holds them.
    assert newer["statement"].endswith(
        " 2 runs read it. 2 runs are not shown: their rows are in a namespace this call"
        " did not read, were erased, or were never opened."
    )
    assert older["statement"].endswith(
        " 1 run read it. 1 run is not shown: its row is in a namespace this call did not"
        " read, was erased, or was never opened."
    )
    assert answer["statement"] == (
        f"The record holds reads of 2 revisions of this memory from {answer['since']} to"
        f" {answer['until']}."
    )
    # The answer holds no content and no reader.
    text = str(answer)
    for private in (FIRST, SECOND, team.subject, first["content_sha256"]):
        assert private not in text


def test_a_replaced_document_lists_two_revisions(team: _Team, ch_client: Any) -> None:
    uri = f"doc://handbook/metrics-{uuid.uuid4().hex[:6]}"
    team.ok("knowledge.add", agent="w", source_uri=uri, content=FIRST)

    def stored() -> dict[str, Any] | None:
        got = team.ok("knowledge.get", source_uri=uri, consumer="loom-ui")
        return got if got["found"] else None

    first = wait_until(stored, description="the document reads back")
    assert (
        team.ok("knowledge.get", source_uri=uri, run="run-before")["revision"]
        == (first["revision"])
    )
    team.ok("knowledge.add", agent="w", source_uri=uri, content=SECOND)

    def replaced() -> dict[str, Any] | None:
        got = team.ok("knowledge.get", source_uri=uri, consumer="loom-ui")
        return got if got["revision"] != first["revision"] else None

    second = wait_until(replaced, description="the replacement is served")
    team.ok("knowledge.get", source_uri=uri, run="run-after")

    def both() -> dict[str, Any] | None:
        answer = team.revisions(uri, kind="document")
        return answer if len(answer["revisions"]) == 2 else None

    answer = wait_until(both, description="both revisions are listed")

    newer, older = answer["revisions"]
    assert (newer["versions"], older["versions"]) == (
        [str(second["revision"])],
        [str(first["revision"])],
    )
    for revision in (newer, older):
        # A document's version is a revision number: it encodes no write time.
        assert revision["written_at"] is None and revision["comparable"] is True
        assert (revision["receipts"], revision["runs"]) == (1, 1)
        assert revision["statement"].startswith(f"Revision {revision['versions'][0]}. ")
    assert answer["statement"].startswith("The record holds reads of 2 revisions of this document")


def test_a_skill_fetched_under_a_run_lists_the_run_under_its_revision(
    control_plane_url: str, ch_client: Any
) -> None:
    space = Space(control_plane_url, "revision-runs-skill")
    name, reviewer = space.name(), space.person("reviewer@example.test")
    viewer = space.token("sa:skill-reader", "viewer")
    saved = space.save(space.token("sa:skill-author"), folder(name), expected_revision=0)
    assert space.publish(reviewer, name, saved).status_code == 200
    body = {"org": space.org, "namespace": space.ns}
    headers = {"Authorization": f"Bearer {viewer}", "X-Loom-Run-Id": "run-with-the-skill"}
    with httpx.Client(base_url=control_plane_url, timeout=60.0) as c:
        fetched = c.post("/v1/skill.get", json={**body, "name": name}, headers=headers)
    assert fetched.status_code == 200 and fetched.json()["revision"] == 1, fetched.text[:300]
    space.receipts(ch_client, name, 1)

    answer = space.ok("run.revision_runs", viewer, kind="skill", key=name)

    assert (answer["found"], answer["revisions_total"]) == (True, 1)
    [revision] = answer["revisions"]
    assert (revision["versions"], revision["runs"], revision["receipts"]) == (["1"], 1, 1)
    assert revision["written_at"] is None
    assert revision["statement"].startswith("Revision 1. The record holds 1 read of it by 1 reader")
    assert saved["content_sha256"] not in str(answer)


def test_a_read_from_an_inspecting_client_is_not_counted(team: _Team, ch_client: Any) -> None:
    """A person's look at an item in the dashboard is receipted and is no served read.
    Fails when `receipts`, `readers`, a served time or `found` moves after one."""
    for key, value in ((KEY, FIRST), ("metric/only-looked-at", SECOND)):
        team.ok("memory.set", agent="w", memory_key=key, value=value, memory_type="semantic")
    team.ok("memory.get", agent="w", memory_key=KEY)
    team.served(ch_client, KEY, 1)
    before = team.revisions()

    looker = team.mint(
        org=team.org, namespaces=[team.ns], roles=["writer"], subject="person-who-looks"
    )
    for key in (KEY, "metric/only-looked-at"):
        looked = team.post(
            "memory.get", token=looker, agent="w", memory_key=key, consumer="loom-ui"
        )
        assert looked.status_code == 200 and looked.json()["found"], looked.text[:300]
    team.served(ch_client, KEY, 2)
    team.served(ch_client, "metric/only-looked-at", 1)

    assert before["found"] is True and before["revisions"][0]["receipts"] == 1
    after = team.revisions()
    assert (after["found"], after["revisions"], after["revisions_total"]) == (
        True,
        before["revisions"],
        1,
    )
    # An item only a person looked at was served to nobody.
    assert team.revisions("metric/only-looked-at")["found"] is False


@pytest.mark.asyncio
async def test_a_sessions_reads_count_under_session_runs(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """A read made in an MCP session carries the session's own run, which holds no
    grade. Fails when that label counts under `runs`."""
    team = _Team(control_plane_url, mint_test_token, "revision-runs-session")
    team.ok("memory.set", agent="w", memory_key=KEY, value=FIRST, memory_type="semantic")
    session = uuid.uuid4().hex

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:

        async def read() -> bool:
            got = await _op(c, team.token, session, "memory.get", namespace=team.ns, memory_key=KEY)
            return bool(got["found"])

        await eventually(read, description="the session reads the definition")

    def counted() -> dict[str, Any] | None:
        answer = team.revisions()
        return answer if answer["found"] else None

    answer = wait_until(counted, description="the session's read is counted")
    [revision] = answer["revisions"]
    assert (revision["session_runs"], revision["runs"], revision["unlabelled_receipts"]) == (
        1,
        0,
        0,
    )
    assert revision["receipts"] >= 1
    assert revision["statement"].endswith(
        " 1 MCP session read it under the session's own run, which holds no grade."
    )


def test_a_pack_retried_under_one_run_counts_one_run_and_two_receipts(
    team: _Team, ch_client: Any
) -> None:
    team.ok("memory.pin", agent="w", memory_key=KEY, value=FIRST)
    pack = {"agent": "w", "mode": "startup"}

    def served() -> bool:
        return KEY in team.ok("context.pack", **pack, consumer="loom-ui")["rendered"]

    wait_until(served, description="the pack serves the pinned definition")
    for _ in range(2):
        assert KEY in team.ok("context.pack", **pack, run="run-retried")["rendered"]

    def twice() -> dict[str, Any] | None:
        answer = team.revisions()
        counted = sum(r["receipts"] for r in answer["revisions"])
        return answer if counted >= 2 else None

    answer = wait_until(twice, description="both packs are counted")

    [revision] = answer["revisions"]
    assert (revision["receipts"], revision["runs"], revision["session_runs"]) == (2, 1, 0)
    assert revision["statement"].endswith(
        " 1 run read it. 1 run is not shown: its row is in a namespace this call did not"
        " read, was erased, or was never opened."
    )


def test_more_pairs_than_the_cap_cut_the_oldest_and_say_truncated(
    team: _Team, ch_client: Any
) -> None:
    """513 pairs: one content read under 512 versions, and an older content read longest
    ago. One read takes 512, so the oldest is left out, and the answer says it is cut
    and gives no total."""
    from server.tasks.domain.revision_outcomes import PAIR_CAP

    now = _this_second()
    rows = [
        team.receipt(now - timedelta(seconds=PAIR_CAP - n), 1000 + n, "a" * 64, run="run-1")
        for n in range(PAIR_CAP)
    ]
    rows.append(team.receipt(now - timedelta(hours=1), 7, "b" * 64, run="run-0"))
    team.store(ch_client, rows)

    answer = team.revisions()

    assert (answer["found"], answer["truncated"], answer["revisions_total"]) == (True, True, None)
    [revision] = answer["revisions"]
    assert revision["versions"] == [str(1000 + n) for n in range(PAIR_CAP)]
    assert (revision["receipts"], revision["runs"]) == (PAIR_CAP, 1)
    assert "the oldest are left out and the total is not known" in answer["statement"]
    # Within the cap the same item answers whole.
    recent = team.revisions(since=(now - timedelta(minutes=30)).isoformat())
    assert (recent["truncated"], recent["revisions_total"]) == (False, 1)


@pytest.mark.slow
@pytest.mark.asyncio
async def test_an_erased_readers_receipts_leave_the_answer(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """Nothing is stored for the answer: it is read from the receipts at call time, so
    an erased user's reads are in no count of the next one."""
    from loom import Agent

    team = _Team(control_plane_url, mint_test_token, "revision-runs-erased")
    erased, kept = f"alice-{uuid.uuid4().hex[:6]}", f"bob-{uuid.uuid4().hex[:6]}"
    now = _this_second()
    team.store(
        ch_client,
        [
            team.receipt(now, 5, "a" * 64, run="run-a", user=erased),
            team.receipt(now, 5, "a" * 64, run="run-b", user=kept),
            team.receipt(now, 6, "b" * 64, run="run-a", user=erased),
        ],
    )
    before = team.revisions()
    assert [(r["versions"], r["receipts"], r["readers"]) for r in before["revisions"]] == [
        (["6"], 1, 1),
        (["5"], 2, 2),
    ]
    token = mint_test_token(org=team.org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    async with Agent(
        org=team.org,
        namespace=team.ns,
        agent="platform-admin",
        base_url=control_plane_url,
        api_key=token,
    ) as admin:
        result = await admin.erasure.request_user_id(erased, requester="ops@example.com")
    assert result["status"] == "completed", result

    after = team.revisions()

    assert [
        (r["versions"], r["receipts"], r["readers"], r["runs"]) for r in after["revisions"]
    ] == [(["5"], 1, 1, 1)]
    assert after["revisions_total"] == 1


def test_an_item_never_served_and_an_item_that_does_not_exist_answer_alike(team: _Team) -> None:
    team.ok("memory.set", agent="w", memory_key="metric/never-served", value=FIRST)
    until = _this_second()
    window = {"since": (until - timedelta(days=7)).isoformat(), "until": until.isoformat()}

    stored = team.revisions("metric/never-served", **window)
    missing = team.revisions("metric/no-such-key", **window)

    assert stored.pop("key") == "metric/never-served"
    assert missing.pop("key") == "metric/no-such-key"
    assert stored == missing
    assert (stored["found"], stored["revisions"], stored["revisions_total"]) == (False, [], 0)
    assert stored["truncated"] is False
    assert stored["statement"] == (
        f"No served read of this memory is on record from {stored['since']} to"
        f" {stored['until']}. An item that was never served and one that does not exist"
        " answer alike."
    )


def test_a_narrowed_token_is_refused(team: _Team, ch_client: Any) -> None:
    """An item's receipts count reads other users made: a token bound to one user's rows
    is refused by the transport, with or without a read on record."""
    team.store(ch_client, [team.receipt(_this_second(), 5, "a" * 64, run="run-a")])
    assert team.revisions()["found"] is True
    narrowed = team.mint(
        org=team.org,
        namespaces=[team.ns],
        roles=["writer"],
        subject="sa:narrowed",
        read_scope="own_user",
        read_user_id="user-1",
    )

    for key in (KEY, "metric/no-such-key"):
        refused = team.post("run.revision_runs", token=narrowed, key=key)
        assert refused.status_code == 403, refused.text[:300]
        assert refused.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
        assert "revisions" not in refused.text


def test_a_refused_window_is_a_422(team: _Team) -> None:
    for window, message in (
        ({"since": "2031-01-01T00:00:00Z"}, "since must be before until and before now"),
        (
            {"since": (_this_second() - timedelta(days=200)).isoformat()},
            "the window spans at most 190 days, as long as a read receipt is kept; shorten it",
        ),
        (
            {"since": "0001-01-01T00:00:00Z", "until": "0001-02-01T00:00:00Z"},
            "since and until must be dates between 1970 and 9999",
        ),
        ({"until": "0001-01-05T00:00:00Z"}, "since and until must be dates between 1970 and 9999"),
    ):
        refused = team.post("run.revision_runs", key=KEY, **window)
        assert refused.status_code == 422, refused.text[:300]
        assert refused.json()["detail"]["message"] == message


# ------------------------------------------------------------------ the reads' cost

_ITEM_ROWS = 200_000
_ROWS_READ_MAX = 440_000  # twice the item's receipts in the window, plus 10%


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import CHClient

    c = CHClient()
    await c.connect()
    yield c
    await c.disconnect()


async def _seed_two_million(ch: Any, org: str, ns: str, at: datetime) -> None:
    """One namespace: 2,000,000 receipts of other items whose keys sort on both sides of
    `KEY`, 200,000 of `KEY` at `at` and 100,000 of it 40 days before."""
    params = {"org": org, "ns": ns, "at": at, "earlier": at - timedelta(days=40), "key": KEY}
    # One insert for each side, so a part holds one side's keys and the item's key is in
    # no other part's range: the rows read do not depend on how many parts there are.
    for side in ("a/", "z/"):
        await ch.execute(
            """
            INSERT INTO loom.read_receipts
                (ts, org, namespace, kind, item_key, version, content_sha256, operation,
                 run_id, actor)
            SELECT {at:DateTime}, {org:String}, {ns:String}, 'memory',
                   concat({side:String}, 'item-', toString(number % 5000)),
                   1, '', 'memory.get', concat('run-', toString(number % 300)), 'sa:other'
            FROM numbers(1000000)
            """,
            {**params, "side": side},
        )
    # Four pairs of two contents; 1,000 run labels, 20 session labels, one in ten reads
    # under no run; 50 readers.
    item = """
        INSERT INTO loom.read_receipts
            (ts, org, namespace, kind, item_key, version, content_sha256, operation, run_id,
             actor, user_id)
        SELECT {ts}, {org:String}, {ns:String}, 'memory', {key:String},
               100 + number % 4, if(number % 4 < 2, repeat('a', 64), repeat('b', 64)),
               'memory.get',
               multiIf(number % 10 = 0, '-',
                       number % 10 = 1,
                       concat('mcp-', leftPad(lower(hex(intDiv(number, 10) % 20)), 40, '0')),
                       concat('run-', toString(number % 1000))),
               'sa:reader', concat('user-', toString(number % 50))
        FROM numbers({rows})
        """
    await ch.execute(
        item.replace("{ts}", "{at:DateTime}").replace("{rows}", str(_ITEM_ROWS)), params
    )
    await ch.execute(
        item.replace("{ts}", "{earlier:DateTime}").replace("{rows}", str(_ITEM_ROWS // 2)), params
    )


async def _logged(ch: Any, tag: str) -> list[dict[str, Any]]:
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    return list(
        await ch.query_all(
            """
            SELECT query, read_rows
            FROM system.query_log
            WHERE type = 'QueryFinish' AND has(tables, 'loom.read_receipts')
              AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))
            ORDER BY event_time_microseconds
            """,
            params={"tag": tag, "tag_sp": f"{tag} "},  # a statement digest may follow the tag
        )
    )


@pytest.mark.usefixtures("ch_target_required")
async def test_an_item_with_200k_receipts_among_two_million_reads_only_its_range(ch: Any) -> None:
    """Both statements read the item's range of the key inside the window. A wrong key
    range reads the namespace's two million other rows; a statement that ignores the
    window reads the item's 100,000 receipts of an earlier month."""
    from server.core.ch import set_query_tag
    from server.memory.app import receipt_reads
    from server.tasks.domain.revision_outcomes import PAIR_CAP, entries_of

    org, ns = unique_org("revision-cost"), "team-metrics"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await _seed_two_million(ch, org, ns, now - timedelta(minutes=30))
    window = {"since": now - timedelta(hours=2), "until": now}
    tag = f"it.revision_cost.{uuid.uuid4().hex[:8]}"

    set_query_tag(tag)
    try:
        pairs = await receipt_reads.revision_pairs(
            ch, org, ns, "memory", KEY, **window, limit=PAIR_CAP + 1
        )
        entries = entries_of(pairs)
        counts = await receipt_reads.revision_counts(
            ch, org, ns, "memory", KEY, **window, groups=[entry.pairs for entry in entries]
        )
    finally:
        set_query_tag("")

    assert sorted((p.version, p.sha256[:1], p.receipts) for p in pairs) == [
        (100, "a", 50_000),
        (101, "a", 50_000),
        (102, "b", 50_000),
        (103, "b", 50_000),
    ]
    assert len(entries) == 2
    assert sorted((c.receipts, c.unlabelled, c.session_runs, c.readers) for c in counts) == [
        (100_000, 10_000, 10, 50),
        (100_000, 10_000, 10, 50),
    ]
    # Each content was read under half of the 800 run labels that are not `-` or a session's.
    assert [c.runs for c in counts] == [400, 400]
    statements = await _logged(ch, tag)
    assert len(statements) == 2, [s["query"][:80] for s in statements]
    assert sum(int(s["read_rows"]) for s in statements) <= _ROWS_READ_MAX, statements


@pytest.mark.usefixtures("ch_target_required")
async def test_an_item_over_the_ceiling_is_refused_with_a_shorter_window(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.errors import ValidationError
    from server.memory.app import receipt_reads
    from server.settings import settings

    org, ns = unique_org("revision-ceiling"), "team-metrics"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await ch.execute(
        """
        INSERT INTO loom.read_receipts
            (ts, org, namespace, kind, item_key, version, operation, run_id)
        SELECT {at:DateTime}, {org:String}, {ns:String}, 'memory', {key:String},
               1 + number % 3, 'memory.get', concat('run-', toString(number % 100))
        FROM numbers(40000)
        """,
        {"org": org, "ns": ns, "key": KEY, "at": now - timedelta(minutes=30)},
    )
    window = {"since": now - timedelta(hours=2), "until": now}
    monkeypatch.setattr(settings, "ch_caller_shaped_max_rows_to_read", 1000)

    with pytest.raises(ValidationError) as pairs_refused:
        await receipt_reads.revision_pairs(ch, org, ns, "memory", KEY, **window, limit=513)
    with pytest.raises(ValidationError) as counts_refused:
        await receipt_reads.revision_counts(
            ch, org, ns, "memory", KEY, **window, groups=[[(1, "")], [(2, "")]]
        )

    for refused in (pairs_refused, counts_refused):
        assert refused.value.status_code == 422
        assert "a shorter window" in str(refused.value)


class _WritesBetween:
    """A client that stores `rows` once its first read has answered."""

    def __init__(self, ch: Any, rows: str, params: dict[str, Any]) -> None:
        self._ch, self._rows, self._params, self.reads = ch, rows, params, 0

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        out = await self._ch.query_all(sql, params=params)
        self.reads += 1
        if self.reads == 1:
            await self._ch.execute(self._rows, self._params)
        return out


@pytest.mark.usefixtures("ch_target_required")
async def test_receipts_written_between_the_two_reads_keep_every_count_consistent(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Receipts of a listed pair and of a new pair land after the first read. The answer
    lists the revisions the first read found, each with a row: the listed pair's count
    takes the new receipt, and the new pair is in no count."""
    from server.tasks.api.models_revision import RunRevisionRunsInput
    from server.tasks.app import revision_runs

    org, ns = unique_org("revision-between"), "team-metrics"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    at = now - timedelta(minutes=5)
    insert = """
        INSERT INTO loom.read_receipts
            (ts, org, namespace, kind, item_key, version, content_sha256, operation, run_id)
        SELECT {at:DateTime}, {org:String}, {ns:String}, 'memory', {key:String},
               v, repeat(h, 64), 'memory.get', concat('run-', toString(v))
        FROM (SELECT arrayJoin({pairs:Array(Tuple(UInt64, String))}) AS p, p.1 AS v, p.2 AS h)
        """
    params = {"org": org, "ns": ns, "key": KEY, "at": at}
    await ch.execute(insert, {**params, "pairs": [(5, "a"), (5, "a"), (6, "b")]})
    late = _WritesBetween(ch, insert, {**params, "pairs": [(6, "b"), (7, "c")]})
    monkeypatch.setattr(revision_runs, "get_client", lambda: late)

    out = await revision_runs.handle_run_revision_runs(
        RunRevisionRunsInput(org=org, namespace=ns, key=KEY)
    )

    # The two reads of the record, then the tally of the runs: no run row is stored,
    # so no run is listed and none is read by id.
    assert late.reads == 3
    assert (out.found, out.revisions_total, out.truncated) == (True, 2, False)
    assert sorted((r.versions, r.receipts, r.runs) for r in out.revisions) == [
        (["5"], 2, 1),
        (["6"], 2, 1),
    ]
    for revision in out.revisions:
        counts = (revision.receipts, revision.unlabelled_receipts, revision.runs, revision.readers)
        assert all(n >= 0 for n in counts) and revision.receipts >= 1
    # The next call lists the new pair.
    monkeypatch.setattr(revision_runs, "get_client", lambda: ch)
    again = await revision_runs.handle_run_revision_runs(
        RunRevisionRunsInput(org=org, namespace=ns, key=KEY)
    )
    assert again.revisions_total == 3


# ------------------------------------------------------------------ the runs of a revision

A, B = "a" * 64, "b" * 64


def _run(
    team: _Team,
    run_id: str,
    *,
    grade: str = "",
    used: tuple[str, ...] = (),
    ns: str = "",
    token: str = "",
) -> None:
    """Open and close a run under `run_id`, in the team's namespace or in `ns`, with
    `used` as its report, and grade it when `grade` is given."""
    scope = {"namespace": ns} if ns else {}
    calls: list[tuple[str, dict[str, Any]]] = [
        ("run.begin", {"agent": "w", "goal": "answer a metrics question"}),
        ("run.complete", {"status": "completed", "memories_used": list(used)}),
    ]
    if grade:
        calls.append(("run.grade", {"grade": grade, "source": "ci"}))
    for op, body in calls:
        r = team.post(op, token=token, run_id=run_id, **scope, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
        assert op != "run.begin" or r.json()["run_id"] == run_id


def _home(team: _Team) -> tuple[str, str]:
    """Another namespace of the team's org, with the token of its one writer."""
    home = f"alice-home-{uuid.uuid4().hex[:6]}"
    return home, team.mint(org=team.org, namespaces=[home], roles=["writer"], subject="alice")


def _one(answer: dict[str, Any]) -> dict[str, Any]:
    [revision] = answer["revisions"]
    return dict(revision)


def _run_counts(revision: dict[str, Any]) -> tuple[int, ...]:
    return (
        revision["runs"],
        revision["runs_readable"],
        revision["runs_elsewhere"],
        revision["runs_ambiguous"],
    )


def _sums_hold(revision: dict[str, Any]) -> None:
    assert sum(_run_counts(revision)[1:]) == revision["runs"]
    assert set(revision["grades"]) == {"pass", "fail", "ungraded"}
    assert sum(revision["grades"].values()) == revision["runs_readable"]
    reliance = (revision["reported"], revision["retrieved_only"], revision["reliance_unknown"])
    assert sum(reliance) == revision["runs_readable"]


def test_two_revisions_of_a_definition_show_their_runs_and_grades(
    team: _Team, ch_client: Any
) -> None:
    """Run A was served the first definition and failed; runs B and C were served the
    corrected one and passed, and B names the key in its report. Fails unless the first
    revision reads 1 run, 0 pass, 1 fail, and the second 2 runs, 2 pass, 1 reported and
    1 retrieved only."""
    team.ok("memory.set", agent="w", memory_key=KEY, value=FIRST, memory_type="semantic")
    first = team.ok("memory.get", agent="w", memory_key=KEY, run="run-a")
    team.served(ch_client, KEY, 1)
    team.ok("memory.set", agent="w", memory_key=KEY, value=SECOND, memory_type="semantic")

    def corrected() -> dict[str, Any] | None:
        got = team.ok("memory.get", agent="w", memory_key=KEY, consumer="loom-ui")
        return got if got["version"] != first["version"] else None

    second = wait_until(corrected, description="the corrected definition reads back")
    for run in ("run-b", "run-c"):
        served = team.ok("memory.get", agent="w", memory_key=KEY, run=run)
        assert served["version"] == second["version"]
    _run(team, "run-a", grade="fail")
    _run(team, "run-b", grade="pass", used=(KEY,))
    _run(team, "run-c", grade="pass")

    def all_three() -> dict[str, Any] | None:
        answer = team.revisions()
        readable = sum(r["runs_readable"] for r in answer["revisions"])
        return answer if readable == 3 else None

    answer = wait_until(all_three, description="the three runs are read")

    newer, older = answer["revisions"]
    assert (newer["versions"], older["versions"]) == (
        [str(second["version"])],
        [str(first["version"])],
    )
    assert _run_counts(older) == (1, 1, 0, 0) and _run_counts(newer) == (2, 2, 0, 0)
    assert older["grades"] == {"pass": 0, "fail": 1, "ungraded": 0}
    assert newer["grades"] == {"pass": 2, "fail": 0, "ungraded": 0}
    assert (older["reported"], older["retrieved_only"], older["reliance_unknown"]) == (0, 1, 0)
    assert (newer["reported"], newer["retrieved_only"], newer["reliance_unknown"]) == (1, 1, 0)
    assert older["flags"] == [] and newer["flags"] == []
    for revision in (newer, older):
        _sums_hold(revision)
    [failed] = older["runs_listed"]
    assert (failed["namespace"], failed["run_id"], failed["status"]) == (
        team.ns,
        "run-a",
        "completed",
    )
    assert (failed["grade"], failed["grade_source"], failed["reported"]) == ("fail", "ci", False)
    assert datetime.fromisoformat(failed["graded_at"]) <= datetime.now(UTC)
    assert {run["run_id"]: (run["grade"], run["reported"]) for run in newer["runs_listed"]} == {
        "run-b": ("pass", True),
        "run-c": ("pass", False),
    }
    assert older["statement"].endswith(
        " 1 run read it. 1 run can be read here: 0 graded pass, 1 graded fail, 0 not graded."
        " Of the runs stored in its namespace, 0 reported relying on it and 1 did not."
    )
    assert newer["statement"].endswith(
        " 2 runs read it. 2 runs can be read here: 2 graded pass, 0 graded fail, 0 not graded."
        " Of the runs stored in its namespace, 1 reported relying on it and 1 did not."
    )


def test_a_run_in_a_namespace_the_caller_cannot_read_counts_elsewhere(
    team: _Team, ch_client: Any
) -> None:
    """Fails when `runs_elsewhere` is not 1, or when the answer holds the run's id, its
    grade or its namespace."""
    home, alice = _home(team)
    label = f"run-at-home-{uuid.uuid4().hex[:6]}"
    _run(team, label, grade="fail", used=(KEY,), ns=home, token=alice)
    team.store(ch_client, [team.receipt(_this_second(), 5, A, run=label)])

    answer = team.revisions()

    revision = _one(answer)
    assert _run_counts(revision) == (1, 0, 1, 0)
    assert revision["grades"] == {"pass": 0, "fail": 0, "ungraded": 0}
    assert (revision["flags"], revision["runs_listed"]) == ([], [])
    _sums_hold(revision)
    assert revision["statement"].endswith(
        " 1 run read it. 1 run is not shown: its row is in a namespace this call did not"
        " read, was erased, or was never opened."
    )
    text = str(answer)
    assert label not in text and home not in text and "fail" not in text.replace("'fail': 0", "")


def test_a_named_run_namespace_the_caller_cannot_read_refuses_the_call(
    team: _Team, ch_client: Any
) -> None:
    """The refusal is the one a document search gives for the name, and a name is never
    skipped: a success with the name left out would read as "no run there"."""
    home, _ = _home(team)
    team.store(ch_client, [team.receipt(_this_second(), 5, A, run="run-a")])
    searched = team.post("knowledge.search", query="handbook", namespaces=[home])
    assert searched.status_code == 403, searched.text[:300]

    for named in ([home], [team.ns, home]):
        refused = team.post("run.revision_runs", key=KEY, run_namespaces=named)
        assert refused.status_code == 403, refused.text[:300]
        assert refused.json()["detail"] == searched.json()["detail"]
        assert "revisions" not in refused.text
    for named in (["@me"], [""], ["n" * 257], [f"ns-{n}" for n in range(101)]):
        invalid = team.post("run.revision_runs", key=KEY, run_namespaces=named)
        assert invalid.status_code == 422, (named[:1], invalid.text[:300])


def test_naming_the_runs_namespace_moves_it_from_elsewhere_to_readable_and_reliance_unknown(
    team: _Team, ch_client: Any
) -> None:
    home, alice = _home(team)
    label = f"run-at-home-{uuid.uuid4().hex[:6]}"
    _run(team, label, grade="pass", used=(KEY,), ns=home, token=alice)
    team.store(ch_client, [team.receipt(_this_second(), 5, A, run=label)])
    both = team.mint(
        org=team.org, namespaces=[team.ns, home], roles=["viewer"], subject="sa:reads-both"
    )

    def asked(**body: Any) -> dict[str, Any]:
        r = team.post("run.revision_runs", token=both, key=KEY, **body)
        assert r.status_code == 200, r.text[:300]
        return _one(r.json())

    unnamed, named = asked(), asked(run_namespaces=[home])

    assert _run_counts(unnamed) == (1, 0, 1, 0) and unnamed["runs_listed"] == []
    assert _run_counts(named) == (1, 1, 0, 0)
    assert named["grades"] == {"pass": 1, "fail": 0, "ungraded": 0}
    # The report names a key of the run's own namespace: it says nothing of this item.
    assert (named["reported"], named["retrieved_only"], named["reliance_unknown"]) == (0, 0, 1)
    [listed] = named["runs_listed"]
    assert (listed["namespace"], listed["run_id"], listed["grade"], listed["reported"]) == (
        home,
        label,
        "pass",
        None,
    )
    assert named["statement"].endswith(
        " 1 run can be read here: 1 graded pass, 0 graded fail, 0 not graded."
        " 1 run stored in another namespace cannot report it: a report names keys of the"
        " run's own namespace."
    )
    _sums_hold(named)


def test_a_later_or_changed_grade_moves_the_run_between_counts(team: _Team, ch_client: Any) -> None:
    team.store(ch_client, [team.receipt(_this_second(), 5, A, run="run-a")])
    _run(team, "run-a")

    def grades() -> dict[str, int]:
        return dict(_one(team.revisions())["grades"])

    assert grades() == {"pass": 0, "fail": 0, "ungraded": 1}
    team.ok("run.grade", run_id="run-a", grade="fail", source="ci")
    assert grades() == {"pass": 0, "fail": 1, "ungraded": 0}
    team.ok("run.grade", run_id="run-a", grade="pass", source="maintainer")
    assert grades() == {"pass": 1, "fail": 0, "ungraded": 0}
    [listed] = _one(team.revisions())["runs_listed"]
    assert (listed["grade"], listed["grade_source"]) == ("pass", "maintainer")


def test_an_erased_run_leaves_the_readable_counts(team: _Team, ch_client: Any) -> None:
    """Fails when a run whose row is gone keeps a grade or a place in the list."""
    label = f"run-erased-{uuid.uuid4().hex[:6]}"
    team.store(
        ch_client,
        [
            team.receipt(_this_second(), 5, A, run=label),
            team.receipt(_this_second(), 5, A, run="run-kept"),
        ],
    )
    _run(team, label, grade="fail")
    _run(team, "run-kept", grade="pass")
    before = _one(team.revisions())
    assert _run_counts(before) == (2, 2, 0, 0)

    ch_client.command(
        "DELETE FROM loom.agent_runs WHERE org = {org:String} AND run_id = {run:String}",
        parameters={"org": team.org, "run": label},
    )

    answer = team.revisions()
    after = _one(answer)
    assert _run_counts(after) == (2, 1, 1, 0)
    assert after["grades"] == {"pass": 1, "fail": 0, "ungraded": 0}
    assert [run["run_id"] for run in after["runs_listed"]] == ["run-kept"]
    assert label not in str(answer)
    _sums_hold(after)


@pytest.mark.asyncio
async def test_a_run_opened_in_an_mcp_session_is_not_an_ungraded_run(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """A run opened inside an MCP session: the session's reads carry the session's own
    run. Fails when they count under a grade, or when `run.reliance` on the run no
    longer lists the item."""
    team = _Team(control_plane_url, mint_test_token, "revision-runs-mcp")
    team.ok("memory.set", agent="w", memory_key=KEY, value=FIRST, memory_type="semantic")
    session = uuid.uuid4().hex

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        begun = await _op(c, team.token, session, "run.begin", namespace=team.ns, goal="answer")

        async def read() -> bool:
            got = await _op(c, team.token, session, "memory.get", namespace=team.ns, memory_key=KEY)
            return bool(got["found"])

        await eventually(read, description="the session reads the definition")

    def counted() -> dict[str, Any] | None:
        answer = team.revisions()
        return answer if answer["found"] else None

    revision = _one(wait_until(counted, description="the session's read is counted"))
    assert revision["session_runs"] == 1
    assert _run_counts(revision) == (0, 0, 0, 0)
    assert revision["grades"] == {"pass": 0, "fail": 0, "ungraded": 0}
    assert revision["runs_listed"] == []

    def relied() -> bool:
        items = team.ok("run.reliance", run_id=begun["run_id"])["items"]
        return KEY in [item["key"] for item in items]

    wait_until(relied, description="run.reliance lists the item under the opened run")


# ------------------------------------------------------------------ the run reads' cost

_LONG = 124  # digits after `run-`: a run id of 128 characters, the longest a run takes
_NAMED = 100
_ROWS_A_NAMESPACE = 2_000
_NAMED_RUN_ROWS = _NAMED * _ROWS_A_NAMESPACE
_LABELS = 2_000  # the item's receipts, each under a run label of its own
_GRANULE = 8_192  # index_granularity of loom.agent_runs and of loom.read_receipts


async def _logged_run_reads(ch: Any, tag: str) -> list[dict[str, Any]]:
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    return list(
        await ch.query_all(
            """
            SELECT query, read_rows, ProfileEvents['SelectedParts'] AS parts
            FROM system.query_log
            WHERE type = 'QueryFinish' AND has(tables, 'loom.agent_runs')
              AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))
            ORDER BY event_time_microseconds
            """,
            params={"tag": tag, "tag_sp": f"{tag} "},
        )
    )


@pytest.mark.usefixtures("ch_target_required")
async def test_two_thousand_runs_with_128_character_ids_are_read(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """50 revisions, each read by 50 runs whose ids are 128 characters: 2,500 labels,
    all listed, so their ids are more than one parameter carries. Fails on "Field value
    too long", or when a label is not read."""
    from server.tasks.api.models_revision import RunRevisionRunsInput
    from server.tasks.app import revision_runs

    org, ns = unique_org("revision-long-ids"), "team-metrics"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    params = {"org": org, "ns": ns, "key": KEY, "at": now - timedelta(minutes=5), "pad": _LONG}
    label = "concat('run-', leftPad(toString(number), {pad:UInt32}, '0'))"
    await ch.execute(
        f"""
        INSERT INTO loom.read_receipts
            (ts, org, namespace, kind, item_key, version, operation, run_id)
        SELECT {{at:DateTime}} - number % 50, {{org:String}}, {{ns:String}}, 'memory',
               {{key:String}}, 1 + intDiv(number, 50), 'memory.get', {label}
        FROM numbers(2500)
        """,
        params,
    )
    await ch.execute(
        f"""
        INSERT INTO loom.agent_runs (org, namespace, agent, run_id, goal, status, grade)
        SELECT {{org:String}}, {{ns:String}}, 'w', {label}, 'g', 'completed',
               if(number % 2 = 0, 'pass', '')
        FROM numbers(2500)
        """,
        params,
    )
    monkeypatch.setattr(revision_runs, "get_client", lambda: ch)

    out = await revision_runs.handle_run_revision_runs(
        RunRevisionRunsInput(org=org, namespace=ns, key=KEY, limit=50)
    )

    assert len(out.revisions) == 50
    assert sum(r.runs for r in out.revisions) == 2500
    assert sum(r.runs_readable for r in out.revisions) == 2500
    assert sum(r.grades["pass"] for r in out.revisions) == 1250
    listed = [run.run_id for r in out.revisions for run in r.runs_listed]
    assert len(listed) == len(set(listed)) == 2500
    assert {len(run_id) for run_id in listed} == {128}


@pytest.mark.usefixtures("ch_target_required")
async def test_run_rows_over_a_hundred_namespaces_stay_in_the_stated_rows(ch: Any) -> None:
    """100 named namespaces, whose names sort together, hold 2,000 run rows each, 20 of
    them under the item's labels; 1,000 namespaces the call does not name hold 2,000,000
    more, under the same labels. Fails when a statement reads more than the granules
    that hold the named namespaces' run rows: one that looks for the labels across the
    organization reads the other two million."""
    from server.core.ch import set_query_tag
    from server.memory.app import receipt_reads
    from server.tasks.store import runs as runs_store

    org, ns = unique_org("revision-run-rows"), "team-metrics"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    params = {"org": org, "ns": ns, "key": KEY, "at": now - timedelta(minutes=5), "pad": _LONG}
    await ch.execute(
        """
        INSERT INTO loom.read_receipts
            (ts, org, namespace, kind, item_key, version, operation, run_id)
        SELECT {at:DateTime}, {org:String}, {ns:String}, 'memory', {key:String},
               5 + number % 2, 'memory.get',
               concat('run-', leftPad(toString(number), {pad:UInt32}, '0'))
        FROM numbers(2000)
        """,
        params,
    )
    # One row in a hundred of a named namespace is under one of the item's labels.
    await ch.execute(
        """
        INSERT INTO loom.agent_runs (org, namespace, agent, run_id, goal, status, grade)
        SELECT {org:String}, concat('m-', leftPad(toString(intDiv(number, 2000)), 3, '0')), 'w',
               if(number % 100 = 0,
                  concat('run-', leftPad(toString(intDiv(number, 100)), {pad:UInt32}, '0')),
                  concat('other-', toString(number))),
               'g', 'completed', if(number % 200 = 0, 'pass', 'fail')
        FROM numbers(200000)
        """,
        params,
    )
    for side in ("a-", "z-"):
        await ch.execute(
            """
            INSERT INTO loom.agent_runs (org, namespace, agent, run_id, goal, status, grade)
            SELECT {org:String}, concat({side:String}, toString(number % 500)), 'w',
                   concat('run-', leftPad(toString(intDiv(number, 500)), {pad:UInt32}, '0')),
                   'g', 'completed', 'fail'
            FROM numbers(1000000)
            """,
            {**params, "side": side},
        )
    named = [ns, *(f"m-{n:03d}" for n in range(_NAMED))]
    window = {"since": now - timedelta(hours=1), "until": now}
    tag = f"it.revision_run_rows.{uuid.uuid4().hex[:8]}"

    set_query_tag(tag)
    try:
        tally = await receipt_reads.run_tally(
            ch,
            org,
            ns,
            "memory",
            KEY,
            **window,
            groups=[[(5, "")], [(6, "")]],
            run_namespaces=named,
            listed=50,
        )
        labels = sorted({label for row in tally for label in row.listed})
        rows = await runs_store.runs_by_id(ch, org, named, labels, key=KEY)
    finally:
        set_query_tag("")

    # Every label has one row in a named namespace: the two million rows under the same
    # labels elsewhere make none ambiguous and take no grade.
    assert sorted((t.runs, t.readable, t.elsewhere, t.ambiguous) for t in tally) == [
        (1000, 1000, 0, 0),
        (1000, 1000, 0, 0),
    ]
    assert sorted((t.passed, t.failed, t.reliance_unknown) for t in tally) == [
        (0, 1000, 1000),
        (1000, 0, 1000),
    ]
    assert len(labels) == len(rows) == 100
    statements = await _logged_run_reads(ch, tag)
    assert len(statements) == 2, [s["query"][:80] for s in statements]
    # The tally reads the named namespaces' run rows and the item's receipts twice; the
    # read by id reads the run rows. A granule is read whole, so in each part a range
    # of the key starts and ends in a granule that can hold other rows: the rows read
    # move with the merges, by at most two granules for each part read.
    stated = (_NAMED_RUN_ROWS + 2 * _LABELS, _NAMED_RUN_ROWS)
    for statement, rows_stated in zip(statements, stated, strict=True):
        edges = 2 * _GRANULE * int(statement["parts"])
        assert int(statement["read_rows"]) <= rows_stated + edges, statement


@pytest.mark.usefixtures("ch_target_required")
async def test_run_rows_over_the_ceiling_say_fewer_run_namespaces_or_a_shorter_window(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.errors import ValidationError
    from server.memory.app import receipt_reads
    from server.settings import settings
    from server.tasks.store import runs as runs_store

    org, ns = unique_org("revision-run-ceiling"), "team-metrics"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    params = {"org": org, "ns": ns, "key": KEY, "at": now - timedelta(minutes=5)}
    await ch.execute(
        """
        INSERT INTO loom.read_receipts
            (ts, org, namespace, kind, item_key, version, operation, run_id)
        SELECT {at:DateTime}, {org:String}, {ns:String}, 'memory', {key:String}, 5,
               'memory.get', concat('run-', toString(number * 200))
        FROM numbers(200)
        """,
        params,
    )
    await ch.execute(
        """
        INSERT INTO loom.agent_runs (org, namespace, agent, run_id, goal, status)
        SELECT {org:String}, {ns:String}, 'w', concat('run-', toString(number)), 'g', 'completed'
        FROM numbers(40000)
        """,
        params,
    )
    window = {"since": now - timedelta(hours=1), "until": now}
    # Above the item's 200 receipts, read twice, and under the namespace's run rows.
    monkeypatch.setattr(settings, "ch_caller_shaped_max_rows_to_read", 1000)

    with pytest.raises(ValidationError) as tally_refused:
        await receipt_reads.run_tally(
            ch, org, ns, "memory", KEY, **window, groups=[[(5, "")]], run_namespaces=[ns], listed=50
        )
    with pytest.raises(ValidationError) as rows_refused:
        ids = [f"run-{n * 200}" for n in range(200)]
        await runs_store.runs_by_id(ch, org, [ns], ids, key=KEY)

    for refused in (tally_refused, rows_refused):
        assert refused.value.status_code == 422
        assert "fewer run namespaces or a shorter window" in str(refused.value)


class _DeletesBetween:
    """A client that deletes the org's run rows once its second read has answered."""

    def __init__(self, ch: Any, org: str) -> None:
        self._ch, self._org, self.reads = ch, org, 0

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        out = await self._ch.query_all(sql, params=params)
        self.reads += 1
        if self.reads == 2:
            await self._ch.execute(
                "DELETE FROM loom.agent_runs WHERE org = {org:String}", {"org": self._org}
            )
        return out


@pytest.mark.usefixtures("ch_target_required")
async def test_run_rows_deleted_between_the_reads_count_elsewhere(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run rows are deleted after the record's reads and before the tally. Fails on
    an error, or on a grade or a listed run for a row that is gone."""
    from server.tasks.api.models_revision import RunRevisionRunsInput
    from server.tasks.app import revision_runs

    org, ns = unique_org("revision-run-gone"), "team-metrics"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    params = {"org": org, "ns": ns, "key": KEY, "at": now - timedelta(minutes=5)}
    await ch.execute(
        """
        INSERT INTO loom.read_receipts
            (ts, org, namespace, kind, item_key, version, operation, run_id)
        SELECT {at:DateTime}, {org:String}, {ns:String}, 'memory', {key:String}, 5,
               'memory.get', concat('run-', toString(number))
        FROM numbers(3)
        """,
        params,
    )
    await ch.execute(
        """
        INSERT INTO loom.agent_runs (org, namespace, agent, run_id, goal, status, grade)
        SELECT {org:String}, {ns:String}, 'w', concat('run-', toString(number)), 'g',
               'completed', 'fail'
        FROM numbers(3)
        """,
        params,
    )
    asked = RunRevisionRunsInput(org=org, namespace=ns, key=KEY)
    monkeypatch.setattr(revision_runs, "get_client", lambda: ch)
    [before] = (await revision_runs.handle_run_revision_runs(asked)).revisions
    assert (before.runs_readable, before.grades["fail"], len(before.flags)) == (3, 3, 1)
    gone = _DeletesBetween(ch, org)
    monkeypatch.setattr(revision_runs, "get_client", lambda: gone)

    [after] = (await revision_runs.handle_run_revision_runs(asked)).revisions

    assert gone.reads == 3
    assert (after.runs, after.runs_readable, after.runs_elsewhere) == (3, 0, 3)
    assert after.grades == {"pass": 0, "fail": 0, "ungraded": 0}
    assert (after.flags, after.runs_listed) == ([], [])
