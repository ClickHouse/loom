"""A namespace's reminder inbox and the reserved reminder task, on a live server and
ClickHouse: the setting takes only an inbox the namespace owns and round-trips through
`namespace.get` and `namespace.list`; a reminder task seeded into `loom.tasks` is hidden
from a narrowed token, in a read and in the answer of a write, and from a token named as
the process; a user erasure deletes
every row version of each reminder that names the user and keeps the others; and a user
erasure run beside a namespace erasure leaves no reminder either of them owns, under one
lease.

Nothing posts a reminder, so each test seeds its rows straight into `loom.tasks`.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from server.core import leases
from server.core.errors import BackendUnavailableError
from server.erasure.store import steps_ledgers
from server.erasure.store.predicates import REMINDER_ACCOUNTS
from server.observability.budget_notifications import writer_lease_name
from server.tasks.domain.reminders import REMINDER_AGENT, REMINDER_KIND, REMINDER_SUBJECT
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

ERIN = "erin@example.com"
OWNER = "owner@example.com"
_COLUMNS = [
    "org",
    "inbox",
    "namespace",
    "task_id",
    "kind",
    "status",
    "blocked_on",
    "title",
    "brief",
    "from_agent",
    "from_subject",
    "version",
]


def _seed(
    ch_client: Any, org: str, namespace: str, inbox: str, accounts: list[str], *, versions: int = 1
) -> str:
    """A reminder as Loom posts one, with `versions` row versions (the later ones
    cancelled, as a reader's dismissal writes them). Returns its id."""
    task_id = str(uuid.uuid4())
    brief = json.dumps({"objective": "Review what waits.", "accounts": accounts})
    for version in range(1, versions + 1):
        status = "blocked" if version == 1 else "cancelled"
        ch_client.insert(
            "loom.tasks",
            [
                [
                    org,
                    inbox,
                    namespace,
                    task_id,
                    REMINDER_KIND,
                    status,
                    "human",
                    f"What waits in {namespace}",
                    brief,
                    REMINDER_AGENT,
                    REMINDER_SUBJECT,
                    version,
                ]
            ],
            column_names=_COLUMNS,
        )
    return task_id


def _tasks(ch_client: Any, org: str, where: str = "1", **parameters: Any) -> set[tuple[str, str]]:
    """The (task id, namespace) of every row version of the org's tasks that matches
    `where`, read without FINAL: a version a merge has not folded away yet counts."""
    return set(
        ch_client.query(
            "SELECT DISTINCT toString(task_id), namespace FROM loom.tasks "
            f"WHERE org = {{org:String}} AND {where}",
            parameters={"org": org, **parameters},
        ).result_rows
    )


class _Api:
    """The server's ops for one org, as an org admin unless a call brings its own token."""

    def __init__(self, client: httpx.AsyncClient, org: str) -> None:
        self.client, self.org = client, org

    async def send(self, op: str, token: str = "", **body: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}"} if token else None
        return await past_rate_limit(
            lambda: self.client.post(f"/v1/{op}", json={"org": self.org, **body}, headers=headers)
        )

    async def post(self, op: str, token: str = "", **body: Any) -> dict[str, Any]:
        response = await self.send(op, token, **body)
        assert response.status_code == 200, response.text
        answer: dict[str, Any] = response.json()
        return answer

    async def erase(self, scope_type: str, scope_value: str) -> dict[str, Any]:
        """The erasure, run again until it completes: a run that found the tasks' writer
        lease held answers `failed` and the next run resumes it."""
        last: dict[str, Any] = {}
        for _ in range(6):
            last = await self.post(
                "erasure.request",
                scope_type=scope_type,
                scope_value=scope_value,
                requester="test-suite",
            )
            if last["status"] == "completed":
                return last
        raise AssertionError(f"the {scope_type} erasure did not complete: {last}")


@pytest.fixture
async def api(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[_Api]:
    org = unique_org("reminder")
    token = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=120,
        trust_env=False,
    ) as client:
        yield _Api(client, org)


async def _two_namespaces(api: _Api) -> tuple[str, str, str, str]:
    """Two registered namespaces, each owning one inbox."""
    main, other = "reminder-main", "reminder-other"
    inbox, other_inbox = "main-reviews", "other-reviews"
    for namespace, name in ((main, inbox), (other, other_inbox)):
        await api.post("namespace.register", namespace=namespace, owner_email=OWNER)
        await api.post("inbox.register", namespace=namespace, inbox=name, owner_agent="reviewer")
    return main, other, inbox, other_inbox


async def test_the_setting_round_trips_and_a_user_erasure_reaches_a_seeded_reminder(
    api: _Api, ch_client: Any, mint_test_token: Any
) -> None:
    org = api.org
    main, other, inbox, other_inbox = await _two_namespaces(api)

    async def stored() -> tuple[str, str]:
        got = await api.post("namespace.get", namespace=main)
        listing = await api.post("namespace.list")
        (listed,) = [row for row in listing["rows"] if row["namespace"] == main]
        return got["reminder_inbox"], listed["reminder_inbox"]

    assert await stored() == ("", "")
    # An inbox another namespace owns, and a name that is no inbox, are refused alike.
    for foreign in (other_inbox, "no-such-inbox"):
        refused = await api.send(
            "namespace.register", namespace=main, owner_email=OWNER, reminder_inbox=foreign
        )
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["code"] == "VALIDATION_FAILED"
        assert "reminder_inbox must name an existing task inbox owned by this namespace" in (
            refused.text
        )
    assert await stored() == ("", "")
    await api.post("namespace.register", namespace=main, owner_email=OWNER, reminder_inbox=inbox)
    assert await stored() == (inbox, inbox)
    # A settings write that omits the field keeps the inbox; the empty name clears it.
    await api.post("namespace.register", namespace=main, owner_email=OWNER, description="x")
    assert await stored() == (inbox, inbox)
    await api.post("namespace.register", namespace=main, owner_email=OWNER, reminder_inbox="")
    assert await stored() == ("", "")

    # The kind is Loom's: no caller posts one.
    posted = await api.send(
        "task.create", namespace=main, inbox=inbox, kind=REMINDER_KIND, title="mine"
    )
    assert posted.status_code == 422, posted.text
    assert "reserved for the reminder Loom posts" in posted.text

    names_erin = _seed(ch_client, org, main, inbox, ["alice@example.com", ERIN], versions=2)
    names_others = _seed(ch_client, org, main, inbox, ["alice@example.com"])
    ordinary = (
        await api.post("task.create", namespace=main, inbox=inbox, kind="review", title="read me")
    )["task"]["task_id"]

    async def reads(token: str = "") -> tuple[bool, bool, set[str]]:
        got = await api.post("task.get", token, namespace=main, task_id=names_erin)
        history = await api.post("task.history", token, namespace=main, task_id=names_erin)
        listed = await api.post("task.list", token, namespace=main, inbox=inbox)
        return got["found"], history["found"], {t["task_id"] for t in listed["tasks"]}

    # A reader of the whole namespace reads the reminder with the inbox's other tasks.
    assert await reads() == (True, True, {names_erin, names_others, ordinary})
    # A token narrowed to one user reads no reminder, and the ordinary task as before.
    narrowed = mint_test_token(
        org=org, namespaces=[main], roles=["writer"], read_scope="own_user", read_user_id="u1"
    )
    assert await reads(narrowed) == (False, False, {ordinary})
    # A token named as the process, with no role on the namespace, is not its poster.
    spelled = mint_test_token(org=org, namespaces=[other], subject=REMINDER_SUBJECT)
    got = await api.post("task.get", spelled, namespace=other, task_id=names_erin)
    assert (got["found"], got["task"]) == (False, None)
    mine = await api.post("task.list", spelled, namespace=other, posted_by_me=True)
    assert mine["tasks"] == []
    cancelled = await api.send(
        "task.cancel", spelled, namespace=other, task_id=names_erin, reason="mine"
    )
    assert cancelled.status_code == 404, cancelled.text
    # Its subject has no poster cursor, which would hold every reminder's events.
    cursor = await api.send("task.updates", spelled, namespace=other)
    assert cursor.status_code == 422 and "has no poster cursor" in cursor.text, cursor.text
    stream = await api.client.get(
        "/v1/task/watch",
        params={"org": org, "posted_by_me": 1},
        headers={"Authorization": f"Bearer {spelled}"},
    )
    assert stream.status_code == 422 and "has no poster cursor" in stream.text, stream.text
    # Neither an edit nor a move is taken, from the owner side either.
    edited = await api.send(
        "task.update", namespace=main, task_id=names_others, if_match_version=1, title="x"
    )
    assert edited.status_code == 422 and "a reminder is not edited" in edited.text, edited.text
    await api.post("inbox.register", namespace=main, inbox="main-second", owner_agent="reviewer")
    moved = await api.send(
        "task.reassign", namespace=main, task_id=names_others, to_inbox="main-second", reason="x"
    )
    assert moved.status_code == 422 and "not moved to another inbox" in moved.text, moved.text

    # The narrowed token holds writer on the namespace, and a write serves it no reminder
    # either: one that names the task answers as for a missing task, and a pull leases
    # none, while the same pull by a reader of the whole namespace leases it.
    for op, more in (
        ("task.cancel", {"reason": "seen"}),
        ("task.wont_do", {"reason": "seen"}),
        ("task.unblock", {}),
        ("task.claim", {}),
    ):
        hidden = await api.send(op, narrowed, namespace=main, task_id=names_others, **more)
        assert hidden.status_code == 404, (op, hidden.text)
    # A reopen gives the seeded task the lease row a claim takes, and leaves it `todo`.
    for op in ("task.wont_do", "task.reopen"):
        await api.post(op, namespace=main, task_id=names_others, reason="again")
    pulled = await api.post("task.pull", narrowed, namespace=main, inbox=inbox, limit=5)
    assert REMINDER_KIND not in {t["kind"] for t in pulled["tasks"]}, pulled
    pulled = await api.post("task.pull", namespace=main, inbox=inbox, limit=5)
    assert names_others in {t["task_id"] for t in pulled["tasks"]}, pulled

    reminders = "kind = {kind:String}"
    assert _tasks(ch_client, org, reminders, kind=REMINDER_KIND) == {
        (names_erin, main),
        (names_others, main),
    }
    # The user is erased under a spelling with upper-case letters.
    erased = await api.erase("user_id", "Erin@Example.com")
    assert erased["residue_count"] == 0, erased
    step = {s["step"]: s["rows_affected"] for s in erased["steps"]}
    # Both versions, or the one a merge has folded them into.
    assert step["tasks.reminder_delete"] in (1, 2), erased["steps"]
    # No row version of the reminder that names the user is left; the others are.
    assert _tasks(ch_client, org, "task_id = {id:UUID}", id=names_erin) == set()
    assert _tasks(ch_client, org, REMINDER_ACCOUNTS, spellings=[ERIN]) == set()
    assert _tasks(ch_client, org, reminders, kind=REMINDER_KIND) == {(names_others, main)}
    assert (await reads())[2] == {names_others, ordinary}


@pytest.fixture
async def server_ch() -> AsyncIterator[Any]:
    """The server's own ClickHouse client in this process, for a step called directly."""
    from server.core.ch import get_client, set_query_tag

    client = get_client()
    await client.connect()
    set_query_tag("test.namespace_reminder")
    yield client
    await client.disconnect()


async def test_a_user_erasure_beside_a_namespace_erasure_leaves_no_reminder(
    api: _Api, ch_client: Any, server_ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """40 reminders across two inboxes, a user erasure and a namespace erasure started
    together. Fails when a row version names the user, a row of the erased namespace is
    left, or the two steps do not share the lease."""
    org = api.org
    main, other, inbox, other_inbox = await _two_namespaces(api)
    kept: list[str] = []
    for i in range(20):
        # Half name the user, in each namespace; every second one has a later version.
        accounts = ["alice@example.com", ERIN] if i % 2 else [f"reviewer-{i}@example.com"]
        _seed(ch_client, org, main, inbox, accounts, versions=1 + i % 2)
        task_id = _seed(ch_client, org, other, other_inbox, accounts, versions=1 + (i + 1) % 2)
        if ERIN not in accounts:
            kept.append(task_id)
    seeded = _tasks(ch_client, org)
    assert len(seeded) == 40

    # One lease: while another writer holds it, neither step deletes. The steps wait 30
    # seconds for the lease on a server; here each waits a moment.
    holding = leases.holding

    def brief_wait(name: str, **options: Any) -> Any:
        return holding(name, **{**options, "wait_s": 0.2})

    async with leases.holding(writer_lease_name(org), ttl_s=120, wait_s=5) as held:
        assert held
        monkeypatch.setattr(steps_ledgers.leases, "holding", brief_wait)
        with pytest.raises(BackendUnavailableError):
            await steps_ledgers.delete_reminder_tasks_by_user(org, [ERIN])
        with pytest.raises(BackendUnavailableError):
            await steps_ledgers.delete_tasks_by_namespace(org, main)
        monkeypatch.undo()
    assert _tasks(ch_client, org) == seeded

    user, namespace = await asyncio.gather(api.erase("user_id", ERIN), api.erase("namespace", main))
    assert (user["residue_count"], namespace["residue_count"]) == (0, 0), (user, namespace)

    assert _tasks(ch_client, org, REMINDER_ACCOUNTS, spellings=[ERIN]) == set()
    assert _tasks(ch_client, org, "namespace = {ns:String}", ns=main) == set()
    assert _tasks(ch_client, org) == {(task_id, other) for task_id in kept} and len(kept) == 10
