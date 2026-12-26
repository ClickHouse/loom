# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""What the dashboard's Live tab and `loom live source` show of a live source's checklist,
against real ClickHouse users on the test's own server, through the real HTTP router in
this process. Each `loom` command runs as typed, the credential on standard input or in a
variable, and the router answers its calls.

A write grant is named and nothing is registered, then the same source, fixed, serves once
its spec is approved by digest. An external ClickHouse whose user the registration guide's
statements make is refused until its host is listed and its user fixed, probed ok, kept
serving through a refused rotation, and refused, with a notice to its owners, on the next
check pass after a write grant comes back.

The journey lists the host on this process, not with `loom settings set`: a stored override
binds every process on the test's ClickHouse, the server under test among them, and
`live_private_hosts`, read at startup, takes none."""

from __future__ import annotations

import asyncio
import io
import json
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.live.api.models_sources import (
    LiveSourceListOutput,
    LiveSourceRow,
    LiveSourceSetSpecOutput,
)
from server.live.domain.checks import CHECK_ITEMS, sent_settings_for
from server.memory.domain.trust import actor_for
from tests.integration import _live_targets
from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    head,
    live_targets,
    post,
    served,
    store,
    token,
)
from tests.integration._resources import ch_target, unique_org
from tests.integration.test_live_checklist import _reminded
from tests.integration.test_live_egress_hosts import _mode
from tests.integration.test_live_probes import _pass, _probe_only
from tests.integration.test_live_registration_ready import _OPS, _errors, _spec

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

ROOT = Path(__file__).resolve().parents[2]
NS, NAME = "analytics", "events"
_WINDOW = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T12:00:00Z"}
_CALL = {"op": f"{NS}/{NAME}/errors_by_service", "params": _WINDOW}
# Where the command sends its calls, which never leave this process.
_CLI_URL = "http://loom.invalid"
# The headers of one hop, which the router's own client sets again.
_HOP = frozenset({"host", "content-length", "content-encoding", "transfer-encoding", "connection"})
# The printed number of each checklist item, to its code.
_ITEMS = {item.number: code for code, item in CHECK_ITEMS.items()}
_FAILED = re.compile(r"^  failed: (\d+): ", re.MULTILINE)
_GUIDE = ROOT / "docs/guides/live-clickhouse-registration.md"
# The names the guide's statements create: the settings profile and the quota, which share
# one, the user and its row policy.
_GUIDE_NAMES = re.compile(r"\bloom_live(?:_reader|_own)?\b")
# A setting the guide makes changeable only on a release that has it.
_ADDED_SETTING = re.compile(r"^ALTER SETTINGS PROFILE \S+ ADD SETTINGS (\w+)")

Loom = Callable[..., Awaitable[tuple[int, str, str]]]


@pytest_asyncio.fixture
async def loom(
    served: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> AsyncIterator[Loom]:
    """Runs `loom live <argv>` in a thread as `bearer`, with `stdin` on its standard input:
    its exit code, standard output and standard error. The router of `served` answers each
    call the command makes, on this loop."""
    from loom import cli

    loop = asyncio.get_running_loop()
    monkeypatch.delenv("LOOM_PROFILE", raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", _CLI_URL)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")

    def answer(request: httpx.Request) -> httpx.Response:
        sent = served.request(
            request.method,
            request.url.raw_path.decode("ascii"),
            content=request.content,
            headers={k: v for k, v in request.headers.items() if k not in _HOP},
        )
        got = asyncio.run_coroutine_threadsafe(sent, loop).result(timeout=300)
        kept = [(k, v) for k, v in got.headers.items() if k not in _HOP]
        return httpx.Response(got.status_code, headers=kept, content=got.content)

    class Routed(httpx.AsyncClient):
        """The command's client, whose calls `answer` takes; any other client as it is."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            if str(kwargs.get("base_url", "")).startswith(_CLI_URL):
                kwargs |= {"transport": httpx.MockTransport(answer), "http2": False}
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", Routed)

    async def run(bearer: str, *argv: str, stdin: str = "") -> tuple[int, str, str]:
        monkeypatch.setenv("LOOM_API_KEY", bearer)
        held = io.TextIOWrapper(io.BytesIO(stdin.encode()), encoding="utf-8")
        monkeypatch.setattr("sys.stdin", held)
        capsys.readouterr()
        # The command runs its own event loop.
        code = await asyncio.to_thread(cli.main, ["live", *argv], "loom")
        printed = capsys.readouterr()
        return code, printed.out, printed.err

    yield run


def _source(verb: str, org: str, *rest: str) -> list[str]:
    named = () if verb == "list" else ("--name", NAME)
    return ["source", verb, "--namespace", NS, *named, "--org", org, *rest]


def _fields(connection: dict[str, Any]) -> list[str]:
    """The add command's field tokens for a connection, with no credential."""
    return [
        f"{k}={v}" if isinstance(v, str) else f"{k}:={json.dumps(v)}"
        for k, v in connection.items()
        if k != "credential"
    ]


def _failed_items(printed: str) -> list[str]:
    """The code of each failed item a command printed, in order."""
    return [_ITEMS[int(n)] for n in _FAILED.findall(printed)]


async def _listed(loom: Loom, bearer: str, org: str) -> list[LiveSourceRow]:
    """What `loom live source list --json` prints, read as the op's output."""
    code, out, err = await loom(bearer, *_source("list", org, "--json"))
    assert code == 0, err
    return LiveSourceListOutput.model_validate_json(out).sources


async def _queried(loom: Loom, bearer: str, org: str) -> tuple[str, str | None]:
    """The status and reason of one `loom live query` call of the source."""
    params = [f"{k}={v}" for k, v in _WINDOW.items()]
    code, out, _ = await loom(bearer, "query", _CALL["op"], *params, "--org", org, "--json")
    [call] = json.loads(out)["calls"]
    assert code == (0 if call["status"] == "ok" else 1), call
    return call["status"], call.get("reason")


def _writer(targets: LiveTargets, label: str) -> dict[str, Any]:
    """A user that reads the error events and the view the spec names, and may write to
    the events table: the owner's mistake."""
    _errors(targets)
    user = targets.user(
        label,
        grants=[
            "GRANT SELECT ON {db}.errors TO {user}",
            "GRANT SELECT ON {db}.recent_errors TO {user}",
            "GRANT INSERT ON {db}.events TO {user}",
        ],
    )
    user["objects"] = [*user["objects"], f"{targets.database}.errors"]
    return user


def _guide_user(targets: LiveTargets, password: str) -> str:
    """The user the guide's `sql` block makes, run with the run's names, database and
    `password`, every object it creates dropped afterwards; its login. Two parts stay out
    on this server: `read_overflow_mode`, which the server's default profile already pins
    at `throw` and refuses to see set again (`readonly_one`), and a setting its release
    does not have."""
    block = _GUIDE.read_text(encoding="utf-8").split("```sql\n", 1)[1].split("```", 1)[0]
    text = "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("--"))
    text = _GUIDE_NAMES.sub(lambda m: f"{m.group(0)}_{targets.suffix}", text)
    text = text.replace("analytics.events", f"{targets.database}.events")
    text = text.replace("<password>", password)
    text, pinned = re.subn(r"\s*read_overflow_mode = 'throw',", "", text)
    assert pinned == 1, "the guide's settings profile no longer sets read_overflow_mode"
    login, s = f"loom_live_reader_{targets.suffix}", targets.suffix
    # Dropped last first: the user's policy, the one that keeps every other user reading
    # every row, then the quota, the user and the profile.
    targets.drops += [
        f"DROP SETTINGS PROFILE IF EXISTS loom_live_{s}",
        f"DROP USER IF EXISTS {login}",
        f"DROP QUOTA IF EXISTS loom_live_{s}",
        f"DROP ROW POLICY IF EXISTS loom_live_others_{s} ON system.processes",
        f"DROP ROW POLICY IF EXISTS loom_live_own_{s} ON system.processes",
    ]
    sent = sent_settings_for(targets.version)
    for statement in filter(None, (s.strip() for s in text.split(";"))):
        added = _ADDED_SETTING.match(statement)
        if added and added.group(1) not in sent:
            continue
        if statement.startswith("CREATE ROW POLICY"):
            # Every other user keeps reading every row while the guide's policy exists: the
            # server's users_without_row_policies_can_read_rows may be off.
            targets.ch.command(
                f"CREATE ROW POLICY loom_live_others_{s} ON system.processes USING 1 "
                f"AS PERMISSIVE TO ALL EXCEPT {login}"
            )
        targets.ch.command(statement)
    return login


def _revoke_insert(targets: LiveTargets, login: str) -> None:
    targets.ch.command(f"REVOKE INSERT ON {targets.database}.events FROM {login}")


def _failed(answer: Any) -> list[dict[str, Any]]:
    return [c for c in answer.json()["detail"]["checks"] if not c["ok"]]


async def _rows(served: Any, admin: str, org: str) -> list[LiveSourceRow]:
    listed = await post(served, admin, "live.source.list", {"org": org, "namespace": NS})
    assert listed.status_code == 200, listed.text[:800]
    return LiveSourceListOutput.model_validate(listed.json()).sources


async def _set_and_approve(served: Any, admin: str, org: str, targets: LiveTargets) -> str:
    where = {"org": org, "namespace": NS, "name": NAME}
    set_ = await post(served, admin, "live.source.set_spec", {**where, "spec": _spec(targets)})
    assert set_.status_code == 200, set_.text[:800]
    digest = LiveSourceSetSpecOutput.model_validate(set_.json()).digest
    approved = await post(served, admin, "live.source.approve", {**where, "digest": digest})
    assert approved.status_code == 200, approved.text[:800]
    assert LiveSourceRow.model_validate(approved.json()).serving == "ready"
    return digest


async def test_a_write_grant_is_named_and_nothing_is_registered(
    served: Any,
    live_targets: LiveTargets,
    mint_test_token: Any,
    loom: Loom,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = _writer(live_targets, "live_tab_write")
    org = unique_org("live-tab")
    admin = token(mint_test_token, org, NS, "admin")
    body = {"org": org, "namespace": NS, "name": NAME, **user}

    # The tab's add: the write grant fails its item and nothing is registered.
    refused = await post(served, admin, "live.source.add", body)
    assert refused.status_code == 422, refused.text[:800]
    assert refused.json()["detail"]["reason"] == "checklist"
    [grants] = _failed(refused)
    assert grants["code"] == "grants"
    assert await _rows(served, admin, org) == []

    # The command names the same item, in the server's sentence, and registers nothing.
    monkeypatch.setenv("LIVE_PW", user["credential"])
    add = _source("add", org, *_fields(user), "--credential-env", "LIVE_PW")
    code, out, _ = await loom(admin, *add)
    assert code == 1
    assert out.splitlines()[:2] == [
        f"{NAME}: refused; nothing was registered",
        f"  failed: {grants['item']}: {grants['sentence']}",
    ]
    assert await _rows(served, admin, org) == []

    _revoke_insert(live_targets, user["login"])
    code, out, err = await loom(admin, *add)
    assert (code, out.splitlines()[0]) == (0, f"{NAME}: pending"), err
    digest = await _set_and_approve(served, admin, org, live_targets)
    [row] = await _rows(served, admin, org)
    assert (row.serving, row.active_spec, row.pending) == ("ready", digest, None)
    assert row.breaker == "closed" and row.org_cap and row.org_cap > 0
    [printed] = await _listed(loom, admin, org)
    assert (printed.serving, printed.active_spec) == ("ready", digest)
    assert user["credential"] not in printed.model_dump_json()


async def test_an_external_clickhouse_is_registered_rotated_and_refused_after_a_new_grant(
    served: Any,
    live_targets: LiveTargets,
    mint_test_token: Any,
    loom: Loom,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from server.core import hosts
    from server.core.ch import get_client, own_write_reads
    from server.live.app import egress_hosts, registrations
    from server.live.store import sources
    from server.live.workers import checks as check_pass
    from server.tasks.app import inbox_notices

    host = _live_targets.host()
    # The target listens on loopback, which the egress check never refuses: here it reads
    # as an external host, and as no endpoint setting's host.
    loopback = hosts.is_loopback_host
    monkeypatch.setattr(hosts, "is_loopback_host", lambda h: h != host and loopback(h))
    monkeypatch.setattr(hosts, "configured_hosts", lambda: frozenset())
    monkeypatch.setattr(hosts, "_observers", [])
    monkeypatch.setattr(hosts, "_approved", {})
    monkeypatch.setattr(egress_hosts, "_read", True)
    # The registrations a check pass takes, before the probe pass below stubs them out.
    due = sources.due_for_check
    org = unique_org("live-journey")
    admin = token(mint_test_token, org, NS, "admin")
    db, password = live_targets.database, f"pw-{uuid.uuid4().hex}"
    _errors(live_targets)
    target = ch_target()
    connection = {
        "host": host,
        "port": int(target["port"]),
        "secure": bool(target["secure"]),
        "database": db,
        "login": f"loom_live_reader_{live_targets.suffix}",
        "objects": [f"{db}.events", f"{db}.errors"],
    }
    add = _source("add", org, *_fields(connection), "--credential-file", "-")
    rotate = _source("rotate", org, "--credential-file", "-")
    # What the journey showed, held to its outcome at the end.
    refused: list[list[str]] = []
    try:
        # 1. Egress rule: an unlisted host is refused before anything is stored.
        _mode(monkeypatch, "enforce", "api.example.com")
        code, out, _ = await loom(admin, *add, stdin=password)
        assert code == 1 and f"{host} is not on the outbound host allowlist" in out, out
        refused.append(_failed_items(out))
        assert await _rows(served, admin, org) == []
        _mode(monkeypatch, "enforce", f"api.example.com,{host}")

        # 2. The owner's user, as the guide makes it, with the grants the spec reads; then
        # the owner's mistake, a write grant on a table.
        login = _guide_user(live_targets, password)
        for grant in (
            f"GRANT SELECT ON {db}.errors TO {login}",
            f"GRANT SELECT ON {db}.recent_errors TO {login}",
            f"GRANT INSERT ON {db}.events TO {login}",
        ):
            live_targets.ch.command(grant)

        # 3. Checklist: the write grant is named and nothing is registered; once it is
        # revoked the source registers pending, its password sealed.
        code, out, _ = await loom(admin, *add, stdin=password)
        assert code == 1 and out.splitlines()[0] == f"{NAME}: refused; nothing was registered"
        refused.append(_failed_items(out))
        assert await _rows(served, admin, org) == []
        _revoke_insert(live_targets, login)
        code, out, err = await loom(admin, *add, stdin=password)
        assert (code, out.splitlines()[0]) == (0, f"{NAME}: pending"), err
        stored = await head(org, NS, NAME)
        assert stored is not None and stored["credential_enc"]
        sealed = password not in str(stored["credential_enc"])

        # 4. Spec, read back pending with who set it and when from its stored header row,
        # approval by the digest set-spec printed, and one probe pass: every operation
        # probes ok.
        spec_file = tmp_path / "spec.json"
        spec_file.write_text(json.dumps(_spec(live_targets)), encoding="utf-8")
        code, out, err = await loom(admin, *_source("set-spec", org, "--spec-file", str(spec_file)))
        assert code == 0, err
        printed = re.search(r"; digest ([0-9a-f]{64})$", out, re.MULTILINE)
        assert printed is not None, out
        [waiting] = await _listed(loom, admin, org)
        assert waiting.pending is not None and waiting.pending.set_at is not None
        setter = actor_for(f"admin-{NS}@example.com", is_service_account=True)
        assert (waiting.pending.digest, waiting.pending.set_by) == (printed[1], setter)
        code, out, err = await loom(admin, *_source("list", org))
        assert code == 0, err
        assert f"  pending spec {printed[1][:12]}, set by {setter} at " in out, out
        code, out, err = await loom(admin, *_source("approve", org, "--digest", printed[1]))
        assert (code, out.splitlines()[0]) == (0, f"{NAME}: ready"), err
        _probe_only(monkeypatch, org)
        probed = await _pass()
        assert (probed["probed"], probed["probe_failing"]) == (len(_OPS), 0)
        [row] = await _listed(loom, admin, org)
        assert row.serving == "ready" and {o.probe_state for o in row.operations} == {"ok"}

        # 5. A rotation the target refuses keeps the old password serving; the next one,
        # with the password the target now holds, keeps the source ready.
        code, out, _ = await loom(admin, *rotate, stdin="x" * 24)
        assert code == 1
        assert out.splitlines()[0] == f"{NAME}: refused; the old credential is still in use"
        assert "login" in _failed_items(out)
        kept = await _queried(loom, admin, org)
        new = f"pw-{uuid.uuid4().hex}"
        live_targets.ch.command(f"ALTER USER {login} IDENTIFIED BY '{new}'")
        code, out, err = await loom(admin, *rotate, stdin=new)
        assert (code, out.splitlines()[0]) == (0, f"{NAME}: ready"), err

        # The write grant comes back: the next check pass refuses the source, its calls
        # read unavailable, and its owners get one notice.
        inbox = await _reminded(served, mint_test_token, org, NS)
        live_targets.ch.command(f"GRANT INSERT ON {db}.events TO {login}")
        row_now = await head(org, NS, NAME)
        assert row_now is not None
        await sources.insert(
            row_now
            | {
                "version": int(row_now["version"]) + 1,
                "checked_at": row_now["checked_at"].replace(year=2000),
            }
        )
        registrations.invalidate(org, NS, NAME)

        async def only_this_org(*args: Any, **kw: Any) -> list[dict[str, Any]]:
            return [r for r in await due(*args, **kw) if r["org"] == org]

        monkeypatch.setattr(sources, "due_for_check", only_this_org)
        # The inbox notice is delivered in the background: its outcome, once it ran.
        sent: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        deliver = inbox_notices.deliver

        async def delivered(notice: Any) -> bool:
            wrote = await deliver(notice)
            sent.set_result(wrote)
            return wrote

        monkeypatch.setattr(inbox_notices, "deliver", delivered)
        with own_write_reads():
            checked = await check_pass.run_pass()
            assert await asyncio.wait_for(sent, timeout=30)
            notices = await get_client().query_all(
                "SELECT event, note FROM loom.task_events WHERE org = {org:String} "
                "AND inbox = {inbox:String} AND event = 'live.source.refused'",
                params={"org": org, "inbox": inbox},
            )
        registrations.invalidate(org, NS, NAME)
        [row] = await _listed(loom, admin, org)
        assert row.serving == "refused"
        assert await _queried(loom, admin, org) == ("unavailable", "registration_refused")
        [notice] = notices
        assert notice["note"].startswith(
            f"Live source {NAME} in {NS} stopped serving: its checklist failed (grants)."
        )
    finally:
        hosts._allow_cache.clear()

    # Outcome: the registration was refused until it was safe, the credential was sealed,
    # the host passed only once listed, the failed rotation kept the old credential
    # serving, and the added grant was caught within one pass.
    outcome = (refused, sealed, kept, checked["checked"], checked["refused"])
    assert outcome == ([["host"], ["grants"]], True, ("ok", None), 1, 1)
