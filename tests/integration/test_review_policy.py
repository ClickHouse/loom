"""A namespace's review rule against running servers: with `review_policy` set to
`independent`, new shared memory from a service account is never served. A
`memory.set`, a `memory.bulk_set`, an extraction and an import store a new key as a
proposal and leave a key that holds a fact as it is; every other route is refused with
403 at the commit and stores nothing; a person's write, a private-scope write and a
rewrite that keeps the served content are stored. Only a person turns the rule on or
off, and only on a server that requires sign-in.

Two servers share the store: the one under test (LOOM_BASE_URL), and one this module
starts that requires sign-in, since the rule turns on only there. Every call carries a
token minted with the servers' secret. No model is called.

Skips without LOOM_BASE_URL (tests/integration/conftest.py). Runs under either storage
authority; the in-process cases run under the authority this process is configured for.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from server.core import pg
from server.core.ch import get_client, set_query_tag
from server.core.errors import AuthInsufficientError, OverloadedError
from server.memory.api.models_bulk import MemoryBulkSetInput, MemorySetFromMessagesInput
from server.memory.api.models_crud import MemoryDeleteInput, MemoryRestoreInput, MemorySetInput
from server.memory.app import extraction_queue, webhooks
from server.memory.app.bulk_set import handle_memory_bulk_set
from server.memory.app.extract.handler import handle_memory_set_from_messages
from server.memory.app.restore import handle_memory_restore
from server.memory.app.write import handle_memory_set
from server.memory.domain import review_policy
from server.memory.store import pg_memory, pg_publish, review_gate
from tests.integration._eventually import wait_until
from tests.integration._memory import retire_reversibly
from tests.integration._resources import past_rate_limit, past_rate_limit_sync, unique_org
from tests.integration._spawn import loom_server

pytestmark = pytest.mark.lite_zero_server_uuid  # the module starts a second Loom server

ROOT = Path(__file__).resolve().parents[2]
NS = "team"
AGENT = "release-bot"
ALICE = "alice@loom.test"
BOT = "release-bot"


@pytest.fixture(scope="module")
def strict(control_plane_url: str) -> Iterator[str]:
    """A second server on the same store that requires sign-in."""
    env = {"LOOM_AUTH_REQUIRED": "true", "LOOM_BACKGROUND_WORKERS": "off"}
    with loom_server("review-policy", env) as url:
        yield url


class _Space:
    """A fresh org with one namespace, a person who administers it and a service
    account. `main` is the server under test, `strict` the one that requires sign-in."""

    def __init__(self, mint: Callable[..., str], main: str, strict: str) -> None:
        self.org = unique_org("review-policy")
        self.main, self.strict = main, strict
        self.http = httpx.Client(timeout=120)
        self.tokens = {
            "alice": mint(org=self.org, roles=["admin"], subject=ALICE, is_service_account=False),
            "bot": mint(org=self.org, roles=["admin"], subject=BOT, is_service_account=True),
            # `namespace.list` reads the whole org.
            "owner": mint(
                org=self.org, roles=["org_admin"], subject="owner", is_service_account=False
            ),
        }

    def post(
        self, op: str, body: dict[str, Any], who: str | None, *, base: str | None = None
    ) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.tokens[who]}"} if who else {}
        return self.http.post(
            f"{base or self.main}/v1/{op}",
            json={"org": self.org, "namespace": NS, **body},
            headers=headers,
        )

    def call(self, op: str, body: dict[str, Any], who: str, **kw: Any) -> dict[str, Any]:
        r = self.post(op, body, who, **kw)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        answer: dict[str, Any] = r.json()
        return answer

    def register(self, who: str | None = "alice", **more: Any) -> httpx.Response:
        """`namespace.register` through the server that requires sign-in."""
        return self.post(
            "namespace.register", {"owner_email": ALICE, **more}, who, base=self.strict
        )

    def turn(self, word: str) -> None:
        r = self.register(review_policy=word)
        assert r.status_code == 200, f"{r.status_code} {r.text[:400]}"
        assert r.json()["review_policy"] == word

    def rule(self, *, base: str | None = None) -> str:
        return str(self.call("namespace.get", {}, "alice", base=base)["review_policy"])

    def set(self, key: str, value: Any, who: str, **more: Any) -> httpx.Response:
        return self.post(
            "memory.set", {"agent": AGENT, "memory_key": key, "value": value, **more}, who
        )

    def get(self, key: str, **more: Any) -> dict[str, Any]:
        return self.call("memory.get", {"agent": AGENT, "memory_key": key, **more}, "alice")

    def unserved(self, key: str, **more: Any) -> None:
        """Fails when `key` is served: a read of the key answers a row that is not a
        proposal, or the listing of what the namespace serves names it."""
        got = self.get(key, **more)
        assert got["found"] is False or got["status"] == "proposed", got

        def _listed() -> dict[str, Any] | None:
            # Under the Postgres authority the listing answers once earlier commits
            # reached ClickHouse.
            r = self.post("memory.list", {"agent": AGENT, **more}, "alice")
            if r.status_code == 503 and r.json()["detail"]["code"] == "PROJECTION_BEHIND":
                return None
            assert r.status_code == 200, f"memory.list: {r.status_code} {r.text[:400]}"
            answer: dict[str, Any] = r.json()
            return answer

        listed = wait_until(_listed, max_wait=15, description="the listing of the namespace")
        assert key not in {entry["memory_key"] for entry in listed["entries"]}, key

    def serves(self, key: str, value: Any, **more: Any) -> dict[str, Any]:
        """The read of `key` once it serves `value`: under the Postgres authority a write
        reaches the read after it answers."""

        def _read() -> dict[str, Any] | None:
            got = self.get(key, **more)
            return got if got["found"] and got["value"] == value else None

        return wait_until(_read, max_wait=15, description=f"{key} to serve the written value")

    def landed(self) -> None:
        """A private-scope write by the service account lands, so a later "nothing was
        stored" is read after a write through the same path was stored."""
        stamp = f"a private note {uuid.uuid4().hex}"
        assert self.set("notes/private", stamp, "bot", user_id="u1").status_code == 200
        self.serves("notes/private", stamp, user_id="u1")


@pytest.fixture
def space(
    mint_test_token: Callable[..., str], control_plane_url: str, strict: str
) -> Iterator[_Space]:
    made = _Space(mint_test_token, control_plane_url, strict)
    try:
        yield made
    finally:
        made.http.close()


def _review_required(r: httpx.Response) -> None:
    assert r.status_code == 403, f"{r.status_code} {r.text[:400]}"
    detail = r.json()["detail"]
    assert detail["code"] == "AUTH_INSUFFICIENT", detail
    assert detail["reason"] == "review_required", detail
    assert detail["message"] == review_policy.REVIEW_REQUIRED, detail


def _proposed(r: httpx.Response, *, dry_run: bool = False) -> dict[str, Any]:
    """The answer of a `memory.set` the rule stored as a proposal, or of its dry run."""
    assert r.status_code == 200, f"{r.status_code} {r.text[:400]}"
    out: dict[str, Any] = r.json()
    assert out["status"] == ("" if dry_run else "proposed"), out
    assert out["dry_run"] is dry_run, out
    assert out["advisories"][0] == review_policy.SET_ADVISORY, out
    return out


def _over_fact(r: httpx.Response) -> None:
    assert r.status_code == 409, f"{r.status_code} {r.text[:400]}"
    detail = r.json()["detail"]
    assert detail["code"] == "KEY_HOLDS_FACT", detail
    assert detail["message"] == review_policy.SET_OVER_FACT, detail


def _stored_keys(ch_client: Any, org: str) -> set[str]:
    rows = ch_client.query(
        "SELECT DISTINCT memory_key FROM loom.memory WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    return {str(r[0]) for r in rows}


def _holds(ch_client: Any, org: str, keys: set[str]) -> None:
    """ClickHouse holds exactly `keys` for the org. Under the Postgres authority a row
    reaches ClickHouse after its write answers, so the read waits for the last of them;
    a key stored beyond `keys` never leaves and fails the wait."""
    wait_until(
        lambda: _stored_keys(ch_client, org) == keys,
        max_wait=15,
        description=f"ClickHouse to hold {sorted(keys)} and nothing else",
    )


# --------------------------------------------------------------------- the refusal


def test_a_service_accounts_new_shared_content_is_refused_and_nothing_is_stored(
    space: _Space, ch_client: Any
) -> None:
    """Fails when a service account changes a served row under the rule through
    `memory.update_by_id` or a `memory.pin` that brings another value, or when a
    refused write leaves a row."""
    space.turn("independent")
    wrote = space.set("facts/owned", "written by a person", "alice")
    assert wrote.status_code == 200, wrote.text
    owned = space.serves("facts/owned", "written by a person")
    space.landed()

    _review_required(
        space.post(
            "memory.update_by_id",
            {"memory_id": owned["memory_id"], "value": "revised by id by a bot"},
            "bot",
        )
    )
    # A pin is a `memory.set`: over a fact it answers what the set answers.
    pin = {"agent": AGENT, "memory_key": "facts/owned", "value": "pinned by a bot"}
    _over_fact(space.post("memory.pin", pin, "bot"))

    space.landed()
    assert space.get("facts/owned") == owned
    assert _stored_keys(ch_client, space.org) == {"facts/owned", "notes/private"}


def test_a_persons_write_and_a_private_scope_write_are_stored_as_before(space: _Space) -> None:
    """Fails when the rule refuses a person, a private scope, or a rewrite that keeps
    the served content."""
    space.turn("independent")
    assert space.set("facts/owned", "written by a person", "alice").status_code == 200
    space.serves("facts/owned", "written by a person")
    assert space.set("facts/owned", "revised by a person", "alice").status_code == 200
    space.serves("facts/owned", "revised by a person")
    for scope in ({"user_id": "u1"}, {"session_id": "s1"}):
        assert space.set("notes/mine", "a bot's own note", "bot", **scope).status_code == 200
        space.serves("notes/mine", "a bot's own note", **scope)
    # A pin and a new expiry by the service account each write a version that serves the
    # same content.
    same = {"agent": AGENT, "memory_key": "facts/owned"}
    pinned = space.post("memory.pin", {**same, "value": "revised by a person"}, "bot")
    assert pinned.status_code == 200, pinned.text
    wait_until(lambda: space.get("facts/owned")["pinned"] is True, description="the pin")
    touched = space.post("memory.touch", {**same, "ttl_seconds": 86400}, "bot")
    assert touched.status_code == 200, touched.text
    assert space.get("facts/owned")["value"] == "revised by a person"
    # A pin that brings another value is new content over a fact.
    _over_fact(space.post("memory.pin", {**same, "value": "pinned by a bot"}, "bot"))


def test_after_one_process_turns_the_policy_on_the_next_write_through_another_is_not_served(
    space: _Space,
) -> None:
    """Fails when a write through one server is served after another server answered the
    turn-on: the rule is read at every write, never from a process's cache."""
    assert space.register().json()["review_policy"] == "off"
    assert space.set("facts/before", "from a bot", "bot").status_code == 200
    space.turn("independent")
    _proposed(space.set("facts/after", "from a bot", "bot"))
    space.unserved("facts/after")
    assert space.rule() == space.rule(base=space.strict) == "independent"
    listed = space.call("namespace.list", {}, "owner")["rows"]
    assert [r["review_policy"] for r in listed if r["namespace"] == NS] == ["independent"]
    space.turn("off")
    # The proposal stays one until a person accepts it; the next new key is served.
    assert space.set("facts/later", "from a bot", "bot").status_code == 200
    space.serves("facts/later", "from a bot")
    space.unserved("facts/after")


async def _retire(org: str, key: str) -> None:
    """Tombstone `key` as an expiry does, so `memory.restore` can serve it again."""
    if pg.enabled():
        await pg.open_pool()
    try:
        await retire_reversibly(
            MemoryDeleteInput(org=org, namespace=NS, agent=AGENT, memory_key=key)
        )
    finally:
        if pg.enabled():
            await pg.close_pool()


async def test_a_restore_by_a_service_account_is_refused_and_by_a_person_is_stored(
    space: _Space,
) -> None:
    """Fails when a service account brings a retired row back under the rule, or when a
    person no longer can."""
    assert space.set("facts/retired", "served once", "alice").status_code == 200
    await asyncio.to_thread(space.serves, "facts/retired", "served once")
    await _retire(space.org, "facts/retired")
    await asyncio.to_thread(
        wait_until, lambda: not space.get("facts/retired")["found"], description="the retirement"
    )
    space.turn("independent")
    restore = {"agent": AGENT, "memory_key": "facts/retired"}
    _review_required(space.post("memory.restore", restore, "bot"))
    assert space.get("facts/retired")["found"] is False
    restored = space.post("memory.restore", restore, "alice")
    assert restored.status_code == 200, restored.text
    await asyncio.to_thread(space.serves, "facts/retired", "served once")


# ------------------------------------------------------------- changing the rule


def test_a_service_account_cannot_change_the_policy(space: _Space) -> None:
    """Fails when a service account that administers the namespace turns the rule on or
    off, or when a call of its that leaves the rule alone is refused or resets it."""
    assert space.register().status_code == 200

    def _refused(word: str) -> None:
        r = space.register("bot", review_policy=word)
        assert r.status_code == 403, f"{r.status_code} {r.text[:400]}"
        detail = r.json()["detail"]
        assert detail["code"] == "AUTH_INSUFFICIENT", detail
        assert detail["message"] == "Only a person can change a namespace's review policy."

    _refused("independent")
    assert space.rule() == "off"
    space.turn("independent")
    _refused("off")
    assert space.rule() == "independent"
    # The value it holds, or none, changes nothing and is taken.
    assert space.register("bot", review_policy="independent").status_code == 200
    kept = space.register("bot", description="described by a bot")
    assert kept.status_code == 200 and kept.json()["review_policy"] == "independent"
    assert space.rule() == "independent"


def test_turning_on_without_required_sign_in_is_refused(space: _Space) -> None:
    """Fails when a server that takes calls without a token turns the rule on: every
    such call would be judged as no person's."""

    def _signed_out(r: httpx.Response, text: str) -> None:
        assert r.status_code == 422, f"{r.status_code} {r.text[:400]}"
        detail = r.json()["detail"]
        assert (detail["code"], detail["reason"]) == ("VALIDATION_FAILED", "signed_out"), detail
        assert detail["message"] == text, detail

    body = {"owner_email": ALICE, "review_policy": "independent"}
    _signed_out(
        space.post("namespace.register", body, "alice"),
        "This server does not require sign-in, so independent review cannot be turned on.",
    )
    _signed_out(
        space.post("namespace.register", body, None),
        "Sign in to change a namespace's review policy.",
    )
    # Nothing was registered by either, and `off` on a fresh row changes no rule.
    assert space.call("namespace.get", {}, "alice")["found"] is False
    fresh = space.post(
        "namespace.register", {"owner_email": ALICE, "review_policy": "off"}, "alice"
    )
    assert fresh.status_code == 200 and fresh.json()["review_policy"] == "off"


def test_a_changed_rule_leaves_an_audit_row_naming_the_person(
    space: _Space, ch_client: Any
) -> None:
    """Fails when a change of the rule leaves no audit row, names another actor, or when
    a register that leaves the rule alone writes one."""
    space.turn("independent")
    assert space.register(description="no change of the rule").status_code == 200
    space.turn("off")

    def _rows() -> list[tuple[str, dict[str, Any]]] | None:
        got = ch_client.query(
            "SELECT actor, subject FROM loom.audit_log WHERE org = {org:String} "
            "AND namespace = {ns:String} AND event_type = 'namespace.review_policy' ORDER BY ts",
            parameters={"org": space.org, "ns": NS},
        ).result_rows
        return [(str(a), json.loads(s)) for a, s in got] if len(got) >= 2 else None

    rows = wait_until(_rows, description="the two audit rows")
    assert rows == [
        (f"human:{ALICE}", {"from": "off", "to": "independent"}),
        (f"human:{ALICE}", {"from": "independent", "to": "off"}),
    ]


# ------------------------------------------------------------ the row's other writers


def test_a_namespace_row_written_without_the_column_reads_as_off(
    space: _Space, ch_client: Any
) -> None:
    """A build that predates the column rewrites the row without it. Fails when such a
    row reads as anything but off."""
    space.turn("independent")
    columns = [
        str(r[0])
        for r in ch_client.query(
            "SELECT name FROM system.columns WHERE database = 'loom' AND table = 'namespaces' "
            "AND default_kind NOT IN ('MATERIALIZED', 'ALIAS') AND name != 'review_policy' "
            "ORDER BY position"
        ).result_rows
    ]
    assert "updated_at" in columns
    selected = ", ".join(
        "updated_at + INTERVAL 1 SECOND AS updated_at" if c == "updated_at" else f"`{c}`"
        for c in columns
    )
    ch_client.command(
        f"INSERT INTO loom.namespaces ({', '.join(f'`{c}`' for c in columns)}) "
        f"SELECT {selected} FROM loom.namespaces FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": space.org, "ns": NS},
    )
    assert space.rule() == "off"
    assert space.set("facts/new", "from a bot", "bot").status_code == 200


async def test_another_ops_rewrite_of_the_namespace_row_keeps_the_rule(
    space: _Space, connected: Any
) -> None:
    """Fails when the conversation-logging switch, a delete or a register that names
    other settings writes the row without the rule it held."""
    from server.identity.app.conversation_logging import set_conversation_logging

    space.turn("independent")
    await set_conversation_logging(space.org, NS, True)
    assert space.rule() == "independent"
    assert space.call("namespace.delete", {}, "alice", base=space.strict)["deleted"] is True
    back = space.register(active=True, description="registered again")
    assert back.status_code == 200 and back.json()["review_policy"] == "independent"
    assert space.rule() == "independent"
    _proposed(space.set("facts/new", "from a bot", "bot"))


# ----------------------------------------------------------- the operator's import


def _instance(*args: str) -> subprocess.CompletedProcess[str]:
    """`loom instance <args>` as an operator runs it: a process of its own, whose writes
    name `process:cli:instance`."""
    return subprocess.run(
        [sys.executable, "-m", "server.cli", "instance", *args],
        cwd=ROOT,
        env=os.environ,
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_an_instance_import_restores_served_rows_into_a_namespace_with_the_rule_on(
    space: _Space,
    mint_test_token: Callable[..., str],
    control_plane_url: str,
    strict: str,
    tmp_path: Path,
) -> None:
    """Fails when the rule refuses the operator's import, which writes as no person: its
    restore into a namespace it created with the source's rule on, or its merge into a
    namespace whose rule a person turned on. Fails too when either namespace reads `off`
    afterwards, or stores a service account's new content."""
    restored, merged = "the release train leaves on Tuesdays", "the freeze starts on Friday"
    source = _Space(mint_test_token, control_plane_url, strict)
    try:
        # Shared rows the source serves: in a namespace whose rule is then turned on,
        # which the import creates, and in one the target's own `team` takes in.
        there = {"namespace": "reviewed"}
        assert source.register(**there).status_code == 200
        assert source.set("facts/restored", restored, "bot", **there).status_code == 200
        assert source.register(**there, review_policy="independent").status_code == 200
        assert source.register().status_code == 200
        assert source.set("facts/merged", merged, "bot").status_code == 200
        source.serves("facts/restored", restored, **there)
        source.serves("facts/merged", merged)
    finally:
        source.http.close()
    space.turn("independent")

    bundle, mapping = tmp_path / "bundle", tmp_path / "map.yaml"
    chosen = ("--namespace", "reviewed", "--namespace", NS)  # not the person's own one
    exported = _instance("export", "--org", source.org, *chosen, "--out", str(bundle))
    assert exported.returncode == 0, exported.stderr
    decisions = {"namespaces": {f"{source.org}/{NS}": {"merge": NS}}}
    mapping.write_text(yaml.safe_dump({"orgs": {source.org: space.org}, **decisions}))
    dry = _instance("import", "--bundle", str(bundle), "--map", str(mapping))
    assert dry.returncode == 0, dry.stdout + dry.stderr
    digest = re.search(r"^plan (\w+)$", dry.stdout, re.M)
    assert digest, dry.stdout
    plan = ("--map", str(mapping), "--expect-plan", digest[1], "--apply")
    applied = _instance("import", "--bundle", str(bundle), *plan)
    assert applied.returncode == 0, applied.stdout + applied.stderr

    for namespace, key, value in (
        ("reviewed", "facts/restored", restored),
        (NS, "facts/merged", merged),
    ):
        landed = space.serves(key, value, namespace=namespace)
        assert (landed["actor"], landed["source_class"]) == ("process:cli:instance", "imported")
        rule = space.call("namespace.get", {"namespace": namespace}, "alice")["review_policy"]
        assert rule == "independent", namespace
        _proposed(space.set("facts/new", "from a bot", "bot", namespace=namespace))
        space.unserved("facts/new", namespace=namespace)


# -------------------------------------------------------------- in this process


@pytest.fixture
async def connected() -> AsyncIterator[Any]:
    ch = get_client()
    await ch.connect()
    if pg.enabled():
        await pg.open_pool()
    try:
        yield ch
    finally:
        if pg.enabled():
            await pg.close_pool()
        await ch.disconnect()


@pytest.fixture
def writing_as() -> Iterator[Callable[[str], None]]:
    """Set who this process's writes are judged and audited as; the wired writer is back
    after the test."""
    wired = review_gate._writer, pg_publish._writer

    def _as(actor: str) -> None:
        review_gate.use_writer(lambda: actor)
        pg_publish.use_writer(lambda: actor)

    yield _as
    review_gate.use_writer(wired[0])
    if wired[1] is not None:
        pg_publish.use_writer(wired[1])


def _write(org: str, key: str, namespace: str = NS) -> MemorySetInput:
    return MemorySetInput(
        org=org,
        namespace=namespace,
        agent=AGENT,
        memory_key=key,
        memory_type="episodic",
        value=f"{key} {uuid.uuid4().hex}",
    )


async def _keys(ch: Any, org: str) -> set[str]:
    """The keys the authority and ClickHouse hold for the org."""
    rows = await ch.query_all(
        "SELECT DISTINCT memory_key FROM loom.memory WHERE org = {org:String}",
        params={"org": org},
    )
    keys = {str(r["memory_key"]) for r in rows}
    if pg.enabled():
        async with pg.transaction() as conn:
            heads = await conn.fetch(
                "SELECT memory_key FROM loom.memory_current WHERE org = $1", org
            )
        keys |= {str(h["memory_key"]) for h in heads}
    return keys


async def test_a_failed_policy_read_refuses_a_service_account_with_503_in_both_kinds_of_namespace(
    space: _Space,
    connected: Any,
    writing_as: Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write by a writer who is not a person is stored without its rule,
    in a namespace with the rule on or off, or when the read's failure reaches a person."""
    space.turn("independent")  # NS holds the rule; "open" has no row and reads as off

    async def _down(_ch: Any, _org: str, _namespaces: Any) -> dict[str, str]:
        raise ConnectionError("the namespace table is unreachable")

    monkeypatch.setattr(review_gate, "read", _down)
    writing_as("process:release-bot")
    for namespace in (NS, "open"):
        with pytest.raises(OverloadedError) as refused:
            await handle_memory_set(_write(space.org, "facts/unread", namespace))
        assert refused.value.status_code == 503
        assert refused.value.to_detail() == {
            "code": "OVERLOADED",
            "message": "the namespace's review rule could not be read; nothing was written",
            "retry_after_s": 1,
        }
    writing_as(f"human:{ALICE}")
    for namespace in (NS, "open"):
        await handle_memory_set(_write(space.org, "facts/person", namespace))
    assert await _keys(connected, space.org) == {"facts/person"}


async def test_a_namespace_table_outage_stores_nothing(
    space: _Space,
    connected: Any,
    writing_as: Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rule read fails for a run of writes. Fails when any row of a service account
    lands during the outage, when a person's write is refused during it, or when the
    service account's writes do not land once the read answers again."""
    read = review_gate.read
    outage = {"on": True, "reads": 0}

    async def _flaky(ch: Any, org: str, namespaces: Any) -> dict[str, str]:
        outage["reads"] += 1
        if outage["on"]:
            raise TimeoutError("the namespace table did not answer")
        return await read(ch, org, namespaces)

    monkeypatch.setattr(review_gate, "read", _flaky)
    for n in range(8):
        writing_as("process:release-bot")
        with pytest.raises(OverloadedError):
            await handle_memory_set(_write(space.org, f"outage/bot/{n}"))
        writing_as(f"human:{ALICE}")
        await handle_memory_set(_write(space.org, f"outage/person/{n}"))
    assert outage["reads"] == 8, "a person's write read the rule, or a bot's did not"
    assert await _keys(connected, space.org) == {f"outage/person/{n}" for n in range(8)}
    outage["on"] = False
    writing_as("process:release-bot")
    await handle_memory_set(_write(space.org, "outage/bot/after"))
    assert "outage/bot/after" in await _keys(connected, space.org)


async def _statements(ch: Any, tag: str) -> tuple[dict[int, str], int]:
    """(shape -> one statement of it, for the statements over the namespace registry and
    the memory tables; how many of them read the review rule) this process sent tagged
    `tag`. A timed poll of another table (a cache's watermark) falls under whichever
    write is running."""
    rows = await ch.query_all(
        "SELECT normalized_query_hash AS shape, any(query) AS statement, "
        "countIf(position(query, 'toString(review_policy) AS review_policy') > 0) AS rule "
        "FROM system.query_log WHERE type = 'QueryFinish' "
        "AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String})) "
        "AND (position(query, 'loom.namespaces') > 0 OR position(query, 'loom.memory') > 0) "
        "GROUP BY shape",
        params={"tag": tag, "tag_sp": f"{tag} "},
    )
    shapes = {int(r["shape"]): str(r["statement"])[:300] for r in rows}
    return shapes, sum(int(r["rule"]) for r in rows)


async def test_a_person_issues_the_statements_of_main_and_a_service_account_exactly_one_more(
    space: _Space, connected: Any, writing_as: Callable[[str], None]
) -> None:
    """With the rule off. Fails when a person's write reads the rule, when a service
    account's write does not read it exactly once, or when every write of a service
    account sends a statement over the namespace registry or the memory tables, other
    than that read, that no write of a person sends.

    The statements are compared by shape, write by write: a write's follow-up work runs
    after it answers and a cache refills on its own clock, so two writes do not send the
    same number, and a statement only some writes send is not a write's own."""
    tag, rounds = f"review-policy-{uuid.uuid4().hex}", 4
    for who in ("human:" + ALICE, "process:release-bot"):  # the namespace's first writes
        writing_as(who)
        await handle_memory_set(_write(space.org, f"warm/{who}"))
    for n in range(rounds):
        writing_as(f"human:{ALICE}")
        set_query_tag(f"{tag}-person-{n}")
        await handle_memory_set(_write(space.org, f"measured/person/{n}"))
        writing_as("process:release-bot")
        set_query_tag(f"{tag}-bot-{n}")
        await handle_memory_set(_write(space.org, f"measured/bot/{n}"))
    set_query_tag("")
    await connected.execute("SYSTEM FLUSH LOGS query_log")
    people = [await _statements(connected, f"{tag}-person-{n}") for n in range(rounds)]
    bots = [await _statements(connected, f"{tag}-bot-{n}") for n in range(rounds)]
    assert [rule for _, rule in people] == [0] * rounds
    assert [rule for _, rule in bots] == [1] * rounds
    assert all(shapes for shapes, _ in people), "a person's write logged no statement"
    of_a_person = set().union(*(shapes for shapes, _ in people))
    every_bot_write = set.intersection(*(set(shapes) for shapes, _ in bots))
    more = {shape: bots[0][0][shape] for shape in every_bot_write - of_a_person}
    assert len(more) == 1, more
    assert "toString(review_policy) AS review_policy" in next(iter(more.values())), more


# ----------------------------------------------------------------------- the race


async def test_a_set_racing_the_turn_on_is_a_proposal_or_was_served_before_it(
    space: _Space,
) -> None:
    """Fifty service account writes to new keys while a person turns the rule on
    through another server. Fails when a write that began after the turn-on answered is
    served, when a proposal is served, or when a write that answered as served is
    lost."""
    writes, at_once, turn_on_after = 50, 8, 12
    assert space.register().status_code == 200
    headers = {"Authorization": f"Bearer {space.tokens['bot']}"}
    gate = asyncio.Semaphore(at_once)
    answered = asyncio.Event()
    rule_on = asyncio.Event()
    done = 0
    turned_on_at: list[float] = []
    # key -> (when its last send began, the row's status in a 200, else '')
    sent: dict[str, tuple[float, str]] = {}
    # key -> the answer of a write that stored nothing
    unstored: dict[str, str] = {}

    async with httpx.AsyncClient(base_url=space.main, timeout=120, headers=headers) as http:

        async def _one(n: int) -> None:
            nonlocal done
            key = f"race/{n}"
            began = 0.0
            if n >= writes - at_once:  # the last ones begin after the turn-on answered
                await rule_on.wait()

            async def _send() -> httpx.Response:
                nonlocal began
                began = time.monotonic()
                body = {"org": space.org, "namespace": NS, "agent": AGENT}
                return await http.post(
                    "/v1/memory.set", json={**body, "memory_key": key, "value": f"value {n}"}
                )

            async with gate:
                r = await past_rate_limit(_send)
            if r.status_code == 200:
                sent[key] = (began, str(r.json()["status"]))
                if sent[key][1] == "proposed":
                    _proposed(r)
            else:
                sent[key] = (began, "")
                unstored[key] = str(r.json()["detail"]["code"])
            done += 1
            if done >= turn_on_after:
                answered.set()

        async def _turn_on() -> None:
            await answered.wait()
            await asyncio.to_thread(space.turn, "independent")
            turned_on_at.append(time.monotonic())
            rule_on.set()

        await asyncio.gather(_turn_on(), *(_one(n) for n in range(writes)))

    (turned_on,) = turned_on_at
    # Under the Postgres authority a write may answer a retryable 503 and store nothing:
    # `ADMISSION_CONTENDED` when a policy generation or the namespace's commits kept moving
    # under it, `PROJECTION_BEHIND` when earlier commits are not yet in ClickHouse. No
    # other answer stores nothing: the rule refuses no write to a new key.
    assert set(unstored.values()) <= {"ADMISSION_CONTENDED", "PROJECTION_BEHIND"}, unstored
    assert {status for _, status in sent.values()} <= {"active", "proposed", ""}, sent
    late = {key for key, (began, _) in sent.items() if began > turned_on}
    assert late, "no write began after the turn-on answered"
    after = {sent[key][1] for key in late}
    assert "active" not in after and "proposed" in after, ({k: sent[k] for k in late}, unstored)
    served = {key for key, (_, status) in sent.items() if status == "active"}
    assert served, "no write was served before the turn-on"
    for key in sorted(served):
        await asyncio.to_thread(space.serves, key, f"value {key.removeprefix('race/')}")
    for key in sorted(set(sent) - served):
        space.unserved(key)


# ----------------------------------------------------- under the Postgres authority


@pytest.fixture
async def pg_authority(control_plane_url: str) -> None:
    """Skips unless the server under test and this process run the Postgres authority."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10) as c:
        health = (await c.get("/v1/health")).json()
    if health.get("storage_authority") != "postgres" or not pg.enabled():
        pytest.skip("the server under test is not of the Postgres authority")


async def _heads(org: str) -> set[str]:
    """The keys whose Postgres head is served."""
    async with pg.transaction() as conn:
        rows = await conn.fetch(
            "SELECT memory_key FROM loom.memory_current WHERE org = $1 "
            "AND row->>'tombstoned_at' IS NULL "
            "AND coalesce(row->>'status', 'active') IN ('active', 'conflicted')",
            org,
        )
    return {str(r["memory_key"]) for r in rows}


async def test_the_policy_holds_under_the_postgres_authority(
    pg_authority: None, space: _Space, connected: Any
) -> None:
    """Fails when the Postgres commit stores a service account's new shared content
    under the rule, or refuses a person's."""
    space.turn("independent")
    _proposed(space.set("facts/new", "from a bot", "bot"))
    assert space.set("facts/owned", "written by a person", "alice").status_code == 200
    assert space.set("notes/mine", "a bot's own note", "bot", user_id="u1").status_code == 200
    assert await _heads(space.org) == {"facts/owned", "notes/mine"}


async def test_a_restore_racing_the_turn_on_is_refused_under_the_postgres_authority(
    pg_authority: None,
    space: _Space,
    connected: Any,
    writing_as: Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rule is turned on between a restore's read of it and its commit. Fails when
    the commit does not hold the policy generation it read the rule under, so the
    restored row is served."""
    assert space.set("facts/retired", "served once", "alice").status_code == 200
    await asyncio.to_thread(space.serves, "facts/retired", "served once")
    await retire_reversibly(
        MemoryDeleteInput(org=space.org, namespace=NS, agent=AGENT, memory_key="facts/retired")
    )
    rules_for = review_gate.rules_for
    raced: list[dict[tuple[str, str], str]] = []

    async def _then_turned_on(rows: Any, *, writer: str, ch: Any) -> dict[tuple[str, str], str]:
        rules = await rules_for(rows, writer=writer, ch=ch)
        if not raced:
            # The register's committed insert and its policy bump land before it answers.
            await asyncio.to_thread(space.turn, "independent")
        raced.append(rules)
        return rules

    monkeypatch.setattr(review_gate, "rules_for", _then_turned_on)
    writing_as("process:release-bot")
    restore = MemoryRestoreInput(
        org=space.org, namespace=NS, agent=AGENT, memory_key="facts/retired"
    )
    with pytest.raises((pg_memory.AdmissionContendedError, AuthInsufficientError)):
        await handle_memory_restore(restore)
    assert raced and raced[0] == {(space.org, NS): ""}, "the first read saw the rule off"
    assert "facts/retired" not in await _heads(space.org)
    assert space.get("facts/retired")["found"] is False


# ------------------------------------------------ what a covered memory.set stores


def _rows(ch_client: Any, org: str, key: str) -> list[tuple[str, int, str]]:
    """(status, requires_review, actor) of each live row the org holds under `key`."""
    got = ch_client.query(
        "SELECT toString(status), requires_review, actor FROM loom.memory FINAL "
        "WHERE org = {org:String} AND memory_key = {key:String} AND tombstoned_at IS NULL",
        parameters={"org": org, "key": key},
    ).result_rows
    return [(str(s), int(r), str(a)) for s, r, a in got]


def _pending(space: _Space, key: str, **more: Any) -> dict[str, Any]:
    """The pending proposal of `key`, once the Proposals list serves it."""

    def _listed() -> dict[str, Any] | None:
        listed = space.call("memory.proposals", {"memory_keys": [key], **more}, "alice")
        found = [p for p in listed["proposals"] if p["memory_key"] == key]
        assert len(found) <= 1, found
        return found[0] if found else None

    return wait_until(_listed, description=f"the proposal of {key}")


def _accept(space: _Space, key: str) -> None:
    """A person accepts the pending proposal of `key`, by the hash of the text read."""
    read = space.call("memory.get_by_id", {"memory_id": _pending(space, key)["memory_id"]}, "alice")
    decided = space.call(
        "memory.proposal_decide",
        {
            "memory_keys": [key],
            "decision": "accept",
            "approved_sha256": {key: read["content_sha256"]},
        },
        "alice",
    )
    assert [(d["memory_key"], d["decided"]) for d in decided["results"]] == [(key, True)], decided


def _recalled(space: _Space, query: str) -> set[str]:
    hits = space.call("memory.search", {"agent": AGENT, "query": query}, "alice")["results"]
    return {str(h["memory_key"]) for h in hits}


def test_a_service_accounts_write_to_a_new_key_is_a_proposal_and_says_why(
    space: _Space, ch_client: Any
) -> None:
    """Fails when the row is served, when `status` is not `proposed`, or when the
    advisory or its text is missing."""
    space.turn("independent")
    out = _proposed(space.set("facts/new", "the release train leaves on Tuesdays", "bot"))
    assert out["advisories"][0].startswith("review_required: "), out
    assert out["advisories"][0].endswith(
        "the write is stored as a proposal and is served after an admin accepts it."
    )
    space.landed()
    space.unserved("facts/new")
    pending = _pending(space, "facts/new")
    assert pending["memory_id"] == out["memory_id"]
    assert not review_policy.is_person(pending["actor"]) and pending["actor"].endswith(BOT)
    (row,) = wait_until(
        lambda: _rows(ch_client, space.org, "facts/new"), description="the stored proposal"
    )
    assert row == ("proposed", 1, pending["actor"])


def test_with_an_unparseable_policy_a_service_accounts_write_to_a_new_key_is_a_proposal(
    space: _Space, ch_client: Any
) -> None:
    """A rule word this build does not know. Fails when it reads as off: the write
    would be served."""
    space.turn("independent")
    ch_client.command(
        "INSERT INTO loom.namespaces SELECT * REPLACE ('a-later-rule' AS review_policy, "
        "updated_at + INTERVAL 1 SECOND AS updated_at) FROM loom.namespaces FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": space.org, "ns": NS},
    )
    assert space.rule() == "a-later-rule"
    _proposed(space.set("facts/new", "from a bot", "bot"))
    space.landed()
    space.unserved("facts/new")
    assert _pending(space, "facts/new")["memory_key"] == "facts/new"


def test_a_service_accounts_write_over_a_fact_is_refused_names_the_correction_and_leaves_the_fact(
    space: _Space, ch_client: Any
) -> None:
    """Fails when the write over a key that holds a fact is stored, when its refusal is
    not the 409 that names the correction, or when any field of the fact changed."""
    assert space.set("facts/owned", "written by a person", "alice").status_code == 200
    owned = space.serves("facts/owned", "written by a person")
    space.turn("independent")
    refused = space.set("facts/owned", "revised by a bot", "bot")
    _over_fact(refused)
    assert "knowledge.corrections.open" in refused.json()["detail"]["message"]
    # A write that sent `proposed` itself keeps the refusal it has without the rule.
    own = space.set("facts/owned", "proposed by a bot", "bot", proposed=True)
    assert own.status_code == 409, own.text
    detail = own.json()["detail"]
    assert detail["code"] == "KEY_HOLDS_FACT" and "Propose under a new key" in detail["message"]
    space.landed()
    assert space.get("facts/owned") == owned
    assert [r[0] for r in _rows(ch_client, space.org, "facts/owned")] == ["active"]


@pytest.mark.parametrize("keep_redirect", [True, False])
def test_a_service_accounts_move_is_refused_and_the_fact_stays_served(
    space: _Space, ch_client: Any, keep_redirect: bool
) -> None:
    """`memory.move` retires its source for the row it writes. Fails when that row is
    stored as a proposal: the fact would be served under neither key."""
    assert space.set("facts/owned", "written by a person", "alice").status_code == 200
    owned = space.serves("facts/owned", "written by a person")
    space.turn("independent")
    move = {"agent": AGENT, "from_key": "facts/owned", "to_key": "facts/renamed"}
    _review_required(space.post("memory.move", {**move, "keep_redirect": keep_redirect}, "bot"))
    space.landed()
    assert space.get("facts/owned") == owned
    _holds(ch_client, space.org, {"facts/owned", "notes/private"})
    # A person's move is served as before.
    moved = space.call("memory.move", {**move, "keep_redirect": keep_redirect}, "alice")
    assert moved["to_key"] == "facts/renamed", moved
    space.serves("facts/renamed", "written by a person")


def test_the_proposal_is_not_recalled_until_an_admin_accepts_it(space: _Space) -> None:
    """Fails when recall or a read serves the proposal before a person accepts it, or
    does not serve it afterwards."""
    said = "the quarterly freeze starts on the ninth of December"
    space.turn("independent")
    _proposed(space.set("facts/freeze", said, "bot"))
    space.landed()
    _pending(space, "facts/freeze")
    space.unserved("facts/freeze")
    assert "facts/freeze" not in _recalled(space, said)
    _accept(space, "facts/freeze")
    served = space.serves("facts/freeze", said)
    assert served["status"] == "active", served
    wait_until(lambda: "facts/freeze" in _recalled(space, said), description="the recall")


def test_a_second_write_of_the_key_revises_the_same_proposal(space: _Space, ch_client: Any) -> None:
    """Fails when two writes of one key leave two pending proposals, or when the second
    does not replace the first's value."""
    space.turn("independent")
    first = _proposed(space.set("facts/new", "the first wording", "bot"))
    second = _proposed(space.set("facts/new", "the second wording", "bot"))
    assert second["memory_id"] == first["memory_id"]
    again = _proposed(space.set("facts/new", "the second wording", "bot"))
    assert again["memory_id"] == first["memory_id"]

    def _second() -> dict[str, Any] | None:
        pending = _pending(space, "facts/new")
        return pending if "second" in pending["value_preview"] else None

    wait_until(_second, description="the second wording on the proposal")
    listed = space.call("memory.proposals", {}, "alice")
    assert [p["memory_key"] for p in listed["proposals"]] == ["facts/new"]
    assert [r[0] for r in _rows(ch_client, space.org, "facts/new")] == ["proposed"]
    space.unserved("facts/new")


def test_a_dry_run_reports_the_same_outcome(space: _Space, ch_client: Any) -> None:
    """Fails when a dry run stores a row, answers a new key without the advisory, or
    answers a key that holds a fact with anything but the 409."""
    assert space.set("facts/owned", "written by a person", "alice").status_code == 200
    space.serves("facts/owned", "written by a person")
    space.turn("independent")
    dry = _proposed(space.set("facts/new", "from a bot", "bot", dry_run=True), dry_run=True)
    assert dry["version"] == 0 and dry["noop"] is True, dry
    _over_fact(space.set("facts/owned", "revised by a bot", "bot", dry_run=True))
    space.landed()
    _holds(ch_client, space.org, {"facts/owned", "notes/private"})
    assert space.call("memory.proposals", {}, "alice")["proposals"] == []


def test_a_restatement_of_the_served_value_is_stored_as_before(space: _Space) -> None:
    """Fails when the same bytes over the served row become a proposal or are refused:
    a restatement adds no content."""
    assert space.set("facts/owned", "written by a person", "alice").status_code == 200
    space.serves("facts/owned", "written by a person")
    space.turn("independent")
    restated = space.set("facts/owned", "written by a person", "bot")
    assert restated.status_code == 200, restated.text
    out = restated.json()
    assert out["status"] != "proposed" and out["advisories"] == [], out
    served = space.serves("facts/owned", "written by a person")
    assert served["status"] == "active", served
    assert space.call("memory.proposals", {}, "alice")["proposals"] == []


def test_the_default_changes_nothing(space: _Space) -> None:
    """With the rule off. Fails when a service account's write is not served, or
    carries the advisory."""
    assert space.register().json()["review_policy"] == "off"
    wrote = space.set("facts/new", "from a bot", "bot")
    assert wrote.status_code == 200, wrote.text
    out = wrote.json()
    assert (out["status"], out["advisories"]) == ("active", []), out
    assert space.serves("facts/new", "from a bot")["status"] == "active"
    revised = space.set("facts/new", "revised by a bot", "bot")
    assert revised.status_code == 200 and revised.json()["advisories"] == [], revised.text
    space.serves("facts/new", "revised by a bot")


def test_a_person_signed_in_through_an_mcp_client_is_stored_as_before(space: _Space) -> None:
    """A person's token over the MCP transport. Fails when the rule makes the write a
    proposal: the transport does not decide who writes."""
    space.turn("independent")
    arguments = {"org": space.org, "namespace": NS, "agent": AGENT}
    arguments |= {"memory_key": "facts/mcp", "value": "written by a person over MCP"}
    call = {"name": "loom_op", "arguments": {"op": "memory.set", "arguments": arguments}}
    answered = space.http.post(
        f"{space.main}/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
        headers={"Authorization": f"Bearer {space.tokens['alice']}"},
    )
    assert answered.status_code == 200, answered.text[:400]
    result = answered.json()["result"]
    assert result.get("isError") is not True, result
    out = result["structuredContent"]
    assert out["status"] == "active" and out["advisories"] == [], out
    assert space.serves("facts/mcp", "written by a person over MCP")["status"] == "active"


def test_a_service_accounts_private_scope_write_is_stored_as_before(space: _Space) -> None:
    """Fails when a write to a user's or a session's scope becomes a proposal."""
    space.turn("independent")
    for scope in ({"user_id": "u1"}, {"session_id": "s1"}):
        wrote = space.set("notes/mine", "a bot's own note", "bot", **scope)
        assert wrote.status_code == 200, wrote.text
        out = wrote.json()
        assert (out["status"], out["advisories"]) == ("active", []), out
        assert space.serves("notes/mine", "a bot's own note", **scope)["status"] == "active"


async def _count(ch: Any, tag: str, needle: str) -> int:
    """How many statements this process sent tagged `tag` hold `needle`."""
    row = await ch.query_one(
        "SELECT count() AS n FROM system.query_log WHERE type = 'QueryFinish' "
        "AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String})) "
        "AND position(query, {needle:String}) > 0 AND position(query, 'system.query_log') = 0",
        params={"tag": tag, "tag_sp": f"{tag} ", "needle": needle},
    )
    return int(row["n"])


RULE_READ = "toString(review_policy) AS review_policy"
HELD_KEYS_READ = "SELECT DISTINCT memory_key"


async def test_a_covered_set_issues_exactly_one_rule_read(
    space: _Space, connected: Any, writing_as: Callable[[str], None]
) -> None:
    """With the rule on. Fails when a covered write stored as a proposal reads the rule
    twice (once for its outcome, once at its commit), or not at all."""
    space.turn("independent")
    writing_as("process:release-bot")
    tag = f"review-set-{uuid.uuid4().hex}"
    set_query_tag(tag)
    out = await handle_memory_set(_write(space.org, "measured/new"))
    set_query_tag("")
    assert out.status == "proposed" and out.advisories == [review_policy.SET_ADVISORY]
    await connected.execute("SYSTEM FLUSH LOGS query_log")
    # Under the Postgres authority the write reads and commits its key there, and no
    # ClickHouse statement of the request names the memory table.
    if not pg.enabled():
        assert await _count(connected, tag, "loom.memory") > 0, "the write logged no statement"
    assert await _count(connected, tag, RULE_READ) == 1


# ------------------------------------------------- what a covered batch stores


def _entries(*pairs: tuple[str, str]) -> list[dict[str, Any]]:
    return [{"memory_key": key, "value": value} for key, value in pairs]


def _bulk(space: _Space, entries: list[dict[str, Any]], who: str, **more: Any) -> dict[str, Any]:
    return space.call("memory.bulk_set", {"agent": AGENT, "entries": entries, **more}, who)


def test_a_bulk_write_answers_each_entry(space: _Space, ch_client: Any) -> None:
    """A new key and a held key in one call. Fails when the new key is served or
    missing from `proposed[]`, when the held key is written or missing from
    `skipped_review_required[]`, or when the fact changed."""
    assert space.set("facts/owned", "written by a person", "alice").status_code == 200
    owned = space.serves("facts/owned", "written by a person")
    space.turn("independent")
    out = _bulk(
        space,
        _entries(("facts/owned", "revised by a bot"), ("facts/new", "the bus leaves at nine")),
        "bot",
    )
    assert out["proposed"] == ["facts/new"], out
    assert out["skipped_review_required"] == ["facts/owned"], out
    held, new = out["written"]
    assert (held["memory_key"], held["version"], held["conflict_verdict"]) == (
        "facts/owned",
        0,
        "review_required",
    )
    assert new["memory_key"] == "facts/new" and new["version"] > 0 and new["memory_id"], new
    space.landed()
    space.unserved("facts/new")
    assert space.get("facts/owned") == owned
    assert _pending(space, "facts/new")["memory_id"] == new["memory_id"]
    (row,) = wait_until(
        lambda: _rows(ch_client, space.org, "facts/new"), description="the stored proposal"
    )
    assert row[:2] == ("proposed", 1)
    assert [r[0] for r in _rows(ch_client, space.org, "facts/owned")] == ["active"]


def test_a_bulk_proposal_that_contradicts_a_fact_records_it_and_flags_no_fact(
    space: _Space,
) -> None:
    """Fails when the proposal does not hold the fact's id in `conflict_with`, when the
    fact's row changed, or when accepting the proposal does not land it `conflicted`."""
    said = "Logs are retained for 30 days in the primary region."
    assert space.set("facts/retention", said, "alice").status_code == 200
    fact = space.serves("facts/retention", said)
    space.turn("independent")
    out = _bulk(
        space,
        _entries(("facts/retention-next", "Logs are retained for 90 days in the primary region.")),
        "bot",
    )
    assert out["proposed"] == ["facts/retention-next"], out
    assert out["conflicted"] == ["facts/retention-next"], out
    pending = wait_until(
        lambda: (p := _pending(space, "facts/retention-next"))["conflict_with"] and p,
        description="the contradiction on the proposal",
    )
    assert pending["conflict_with"] == [fact["memory_id"]]
    space.landed()
    assert space.get("facts/retention") == fact
    _accept(space, "facts/retention-next")
    wait_until(
        lambda: space.get("facts/retention-next")["status"] == "conflicted",
        description="the accepted proposal to land conflicted",
    )


async def _versions(ch: Any, org: str) -> dict[tuple[str, str], tuple[int, str]]:
    """(key, memory_id) -> (version, status) of every row the org holds, as FINAL reads
    them."""
    rows = await ch.query_all(
        "SELECT memory_key, toString(memory_id) AS memory_id, version, "
        "toString(status) AS status FROM loom.memory FINAL WHERE org = {org:String}",
        params={"org": org},
    )
    return {
        (str(r["memory_key"]), str(r["memory_id"])): (int(r["version"]), str(r["status"]))
        for r in rows
    }


def test_a_covered_batch_rewrites_no_other_row(space: _Space, ch_client: Any) -> None:
    """In a `newest_wins` namespace: a batch with two statements of one attribute and
    an update of a stored value. Fails when any row other than the batch's own has a
    new version, when a statement of the batch lands superseded, or when the update,
    which retires nothing as a proposal, does not record the fact it contradicts."""
    assert space.register(default_conflict_policy="newest_wins").status_code == 200
    stored = "The capital of the northern province of the old kingdom is Aldmere."
    assert space.set("facts/capital", stored, "alice").status_code == 200
    fact = space.serves("facts/capital", stored)
    turned = space.register(default_conflict_policy="newest_wins", review_policy="independent")
    assert turned.status_code == 200, turned.text
    settings_now = space.call("namespace.get", {}, "alice")
    assert settings_now["review_policy"] == "independent"
    assert settings_now["default_conflict_policy"] == "newest_wins"

    def _others() -> dict[str, tuple[int, str]]:
        got = ch_client.query(
            "SELECT memory_key, version, toString(status) FROM loom.memory FINAL "
            "WHERE org = {org:String} AND NOT startsWith(memory_key, 'batch/')",
            parameters={"org": space.org},
        ).result_rows
        return {str(k): (int(v), str(s)) for k, v, s in got}

    space.landed()
    before = _others()
    out = _bulk(
        space,
        _entries(
            ("batch/office-a", "The head office of the firm is in Brindle."),
            ("batch/office-b", "The head office of the firm is in Kestrel."),
            (
                "batch/capital",
                "The capital of the northern province of the old kingdom is Varnholt.",
            ),
        ),
        "bot",
        detect_updates=True,
    )
    assert sorted(out["proposed"]) == ["batch/capital", "batch/office-a", "batch/office-b"], out
    assert out["value_updates_linked"] == 0, out
    # The substitution `newest_wins` would retire the fact for is held as a conflict.
    assert out["conflicted"] == ["batch/capital"], out
    update = next(r for r in out["written"] if r["memory_key"] == "batch/capital")
    assert update["conflict_verdict"] == "conflict", update
    assert [p["memory_id"] for p in update["peers"]] == [fact["memory_id"]], update
    pending = wait_until(
        lambda: (p := _pending(space, "batch/capital"))["conflict_with"] and p,
        description="the contradiction on the proposal",
    )
    assert pending["conflict_with"] == [fact["memory_id"]]
    space.landed()
    after = _others()
    assert {k: v for k, v in after.items() if k != "notes/private"} == {
        k: v for k, v in before.items() if k != "notes/private"
    }
    assert space.get("facts/capital") == fact
    own = ch_client.query(
        "SELECT memory_key, toString(status), superseded_by FROM loom.memory FINAL "
        "WHERE org = {org:String} AND startsWith(memory_key, 'batch/') ORDER BY memory_key",
        parameters={"org": space.org},
    ).result_rows
    assert [(str(k), str(s), str(by or "")) for k, s, by in own] == [
        ("batch/capital", "proposed", ""),
        ("batch/office-a", "proposed", ""),
        ("batch/office-b", "proposed", ""),
    ]


def test_a_bulk_entry_restating_a_served_row_is_unchanged(space: _Space) -> None:
    """Fails when the same bytes over the served row are listed as skipped under the
    rule or stored as a proposal, or when a repeat of a proposal makes a second one."""
    assert space.set("facts/owned", "written by a person", "alice").status_code == 200
    owned = space.serves("facts/owned", "written by a person")
    space.turn("independent")
    batch = _entries(("facts/owned", "written by a person"), ("facts/new", "from a bot"))
    out = _bulk(space, batch, "bot")
    assert (out["proposed"], out["skipped_review_required"]) == (["facts/new"], []), out
    restated = out["written"][0]
    assert (restated["version"], restated["conflict_verdict"]) == (0, ""), restated
    again = _bulk(space, batch, "bot")
    assert (again["proposed"], again["skipped_review_required"]) == ([], []), again
    assert [r["version"] for r in again["written"]] == [0, 0], again
    space.landed()
    assert space.get("facts/owned") == owned
    listed = space.call("memory.proposals", {}, "alice")
    assert [p["memory_key"] for p in listed["proposals"]] == ["facts/new"]


async def test_a_bulk_dry_run_reports_the_same_lists_and_stores_nothing(
    space: _Space, connected: Any, writing_as: Callable[[str], None]
) -> None:
    """Fails when a dry run stores a row, or answers other lists than the write."""
    assert space.set("facts/owned", "written by a person", "alice").status_code == 200
    await asyncio.to_thread(space.serves, "facts/owned", "written by a person")
    space.turn("independent")
    writing_as("process:release-bot")
    entries = _entries(("facts/owned", "revised by a bot"), ("facts/new", "from a bot"))
    batch = MemoryBulkSetInput(org=space.org, namespace=NS, agent=AGENT, entries=entries)
    dry = await handle_memory_bulk_set(batch, dry_run=True)
    assert (dry.proposed, dry.skipped_review_required) == (["facts/new"], ["facts/owned"])
    await asyncio.to_thread(space.landed)
    assert await _keys(connected, space.org) == {"facts/owned", "notes/private"}
    wrote = await handle_memory_bulk_set(batch)
    assert (wrote.proposed, wrote.skipped_review_required) == (
        dry.proposed,
        dry.skipped_review_required,
    )
    assert [r.conflict_verdict for r in wrote.written] == [r.conflict_verdict for r in dry.written]


async def test_a_covered_batch_issues_one_rule_read_and_one_held_keys_read(
    space: _Space, connected: Any, writing_as: Callable[[str], None]
) -> None:
    """Fails when a covered batch reads the rule twice (for its outcome and at its
    commit) or not at all, or reads the held keys once an entry. Under the Postgres
    authority the held keys are read from its heads, with no ClickHouse statement."""
    space.turn("independent")
    writing_as("process:release-bot")
    entries = _entries(*((f"measured/{n}", f"value {n} {uuid.uuid4().hex}") for n in range(5)))
    batch = MemoryBulkSetInput(org=space.org, namespace=NS, agent=AGENT, entries=entries)
    tag = f"review-bulk-{uuid.uuid4().hex}"
    set_query_tag(tag)
    out = await handle_memory_bulk_set(batch)
    set_query_tag("")
    assert out.proposed == [f"measured/{n}" for n in range(5)]
    await connected.execute("SYSTEM FLUSH LOGS query_log")
    assert await _count(connected, tag, RULE_READ) == 1
    assert await _count(connected, tag, HELD_KEYS_READ) == (0 if pg.enabled() else 1)


async def test_a_persons_bulk_write_issues_the_statements_of_main(
    space: _Space, connected: Any, writing_as: Callable[[str], None]
) -> None:
    """Fails when a person's batch, in a namespace with the rule on, reads the rule or
    the held keys, or is stored as proposals."""
    space.turn("independent")
    writing_as(f"human:{ALICE}")
    entries = _entries(*((f"person/{n}", f"value {n} {uuid.uuid4().hex}") for n in range(3)))
    batch = MemoryBulkSetInput(org=space.org, namespace=NS, agent=AGENT, entries=entries)
    tag = f"review-bulk-person-{uuid.uuid4().hex}"
    set_query_tag(tag)
    out = await handle_memory_bulk_set(batch)
    set_query_tag("")
    assert (out.proposed, out.skipped_review_required) == ([], [])
    assert all(r.version for r in out.written)
    await connected.execute("SYSTEM FLUSH LOGS query_log")
    assert await _count(connected, tag, "loom.memory") > 0, "the batch logged no statement"
    assert await _count(connected, tag, RULE_READ) == 0
    assert await _count(connected, tag, HELD_KEYS_READ) == 0
    for n in range(3):
        served = await asyncio.to_thread(space.serves, f"person/{n}", entries[n]["value"])
        assert served["status"] == "active"


async def test_a_bulk_proposal_is_not_announced(
    space: _Space,
    connected: Any,
    writing_as: Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What a batch hands to the namespace's webhooks. Fails when a covered batch
    announces its proposals, or when a person's batch through the same path announces
    nothing."""
    announced: list[tuple[str, str]] = []

    async def _record(changes: Any, **_kw: Any) -> bool:
        announced.extend((str(event), str(row["memory_key"])) for event, row in changes)
        return False

    monkeypatch.setattr(webhooks, "announce", _record)
    space.turn("independent")

    def _batch(key: str) -> MemoryBulkSetInput:
        entries = _entries((key, f"{key} {uuid.uuid4().hex}"))
        return MemoryBulkSetInput(org=space.org, namespace=NS, agent=AGENT, entries=entries)

    writing_as("process:release-bot")
    covered = await handle_memory_bulk_set(_batch("facts/quiet"))
    assert covered.proposed == ["facts/quiet"]
    writing_as(f"human:{ALICE}")
    await handle_memory_bulk_set(_batch("facts/loud"))
    assert announced == [("memory.written", "facts/loud")]


async def test_a_covered_append_batch_keeps_the_whole_batch_refusal(
    pg_authority: None, space: _Space, connected: Any
) -> None:
    """`memory.append_batch` never splits a request. Fails when a covered append is
    stored in part, or as proposals, under the rule."""
    space.turn("independent")
    items = [{"memory_key": f"events/{n}", "value": f"event {n}"} for n in range(3)]
    refused = space.post("memory.append_batch", {"agent": AGENT, "entries": items}, "bot")
    _review_required(refused)
    space.landed()
    assert await _heads(space.org) == {"notes/private"}
    person = space.post("memory.append_batch", {"agent": AGENT, "entries": items}, "alice")
    assert person.status_code == 200, person.text


# ------------------------------------------------------- extraction and import


async def _replay(space: _Space, *, times: int = 1) -> list[int]:
    """Claim the org's queued extractions and run each `times`, as a job delivered that
    many times; the rows written by each run, then every job marked done."""
    rows = await extraction_queue.claim_batch(
        limit=50, lease_seconds=300, org_filter=space.org, namespace_filter=NS, exclude_orgs=()
    )
    assert rows, "nothing was queued"
    written = []
    for row in rows:
        for _ in range(times):
            written.append(await extraction_queue.replay_row(row))
        await extraction_queue.mark_done(row, written=written[-1])
    return written


async def _queue_states(ch: Any, org: str) -> list[str]:
    rows = await ch.query_all(
        f"SELECT toString(status) AS status FROM {extraction_queue.TABLE} FINAL "
        "WHERE org = {org:String}",
        params={"org": org},
    )
    return sorted(str(r["status"]) for r in rows)


NOTE = re.compile(r"Note (\w+) reads ([^.]+)\.")
SAID = "Note freeze_day reads deploys freeze on Friday afternoons. " + (
    "Note release_branch reads releases ship from the main branch."
)
HELD_KEY, NEW_KEY = "freeze_day", "release_branch"


@pytest.fixture
def notes(require_fake_llm: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake model of this process answers one fact for each `Note <key> reads
    <text>.` of the messages it is asked about, under that key. Its stock answer keys a
    fact by the first words of a sentence of the prompt, the prompt's header included,
    so no test could name the key a fact lands under."""
    from server.llm import fake

    def _facts(user: str, *, agent_rules: bool = False) -> dict[str, Any]:
        current = user.rpartition("current_messages (extract from these):")[2]
        return {
            "facts": [
                {"key": m[1], "value": m[0], "source_message_indices": [0]}
                for m in NOTE.finditer(current)
            ]
        }

    monkeypatch.setattr(fake, "_extract_facts_from_user_prompt", _facts)


def _say(space: _Space, who: str, text: str = SAID, **more: Any) -> dict[str, Any]:
    """`memory.set_from_messages` of one user message, queued for a replay in this
    process; a call the rate limit refuses waits the time the refusal names and is sent
    again."""
    body = {"agent": AGENT, "messages": [{"role": "user", "content": text}], "defer": True}
    r = past_rate_limit_sync(lambda: space.post("memory.set_from_messages", body | more, who))
    assert r.status_code == 200, f"{r.status_code} {r.text[:400]}"
    answer: dict[str, Any] = r.json()
    assert answer["deferred"] is True, answer
    return answer


async def test_extraction_queued_by_a_service_account_leaves_proposals_and_no_error(
    notes: None,
    space: _Space,
    connected: Any,
    ch_client: Any,
    writing_as: Callable[[str], None],
) -> None:
    """Fails when a skipped key stops the extraction, when a new fact is served, when
    the inline answer does not list the proposal and the skipped key, or when the
    deferred job does not end done."""
    assert space.set(HELD_KEY, "The freeze starts on Friday.", "alice").status_code == 200
    fact = await asyncio.to_thread(space.serves, HELD_KEY, "The freeze starts on Friday.")
    space.turn("independent")
    writing_as("process:release-bot")
    inline = await handle_memory_set_from_messages(
        MemorySetFromMessagesInput(
            org=space.org,
            namespace=NS,
            agent=AGENT,
            messages=[{"role": "user", "content": SAID}],
        )
    )
    assert [w.memory_key for w in inline.written] == [NEW_KEY], inline
    assert inline.proposed == [NEW_KEY], inline
    assert [f.model_dump() for f in inline.refused] == [
        {"memory_key": HELD_KEY, "verdict": "review_required"}
    ], inline

    later = "Note rollback_rule reads rollbacks need two approvals from owners."
    await asyncio.to_thread(_say, space, "bot", f"{SAID} {later}")
    # The second fact restates the proposal the inline call stored: one new row.
    assert await _replay(space) == [2]
    assert await _queue_states(connected, space.org) == ["done"]
    await asyncio.to_thread(space.landed)
    for key in (NEW_KEY, "rollback_rule"):
        assert [r[0] for r in _rows(ch_client, space.org, key)] == ["proposed"], key
        space.unserved(key)
    assert space.get(HELD_KEY) == fact


async def test_extraction_queued_by_a_person_is_served(
    notes: None, space: _Space, connected: Any
) -> None:
    """Fails when a job a person queued is replayed as the worker and stored as
    proposals: it writes as that person."""
    space.turn("independent")
    await asyncio.to_thread(_say, space, "alice")
    assert await _replay(space) == [2]
    for key in (HELD_KEY, NEW_KEY):
        served = await asyncio.to_thread(
            wait_until, lambda key=key: (g := space.get(key))["found"] and g
        )
        assert served["status"] == "active" and served["actor"] == f"human:{ALICE}", served


async def test_an_extraction_job_delivered_twice_leaves_one_proposal(
    notes: None, space: _Space, connected: Any, ch_client: Any
) -> None:
    """Fails when the second delivery of a job writes a second proposal for a key, or
    fails."""
    space.turn("independent")
    await asyncio.to_thread(_say, space, "bot")
    assert await _replay(space, times=2) == [2, 2]
    assert await _queue_states(connected, space.org) == ["done"]
    for key in (HELD_KEY, NEW_KEY):
        assert [r[0] for r in _rows(ch_client, space.org, key)] == ["proposed"], key
    listed = space.call("memory.proposals", {}, "alice")
    assert sorted(p["memory_key"] for p in listed["proposals"]) == [HELD_KEY, NEW_KEY]


def test_an_import_by_a_service_account_stores_proposals(space: _Space) -> None:
    """Fails when an import stores a new item as served, changes a key that holds a
    fact, or answers either without its reason; or when a second run writes again."""
    from server.memory.domain.import_keys import import_key

    held, new = "The office closes at six.", "The lift is out of order on Mondays."
    body = {"agent": AGENT, "entries": [{"value": held}, {"value": new}]}
    # The same text under the key the import derives for it, as another agent's fact.
    other = {"agent": "other-agent", "memory_key": import_key(held)}
    wrote = space.post("memory.set", {**other, "value": "It closes at five."}, "alice")
    assert wrote.status_code == 200, wrote.text
    space.turn("independent")
    out = space.call("memory.import", body, "bot")
    assert [(r["outcome"], r["reason"]) for r in out["results"]] == [
        ("refused", "review_required"),
        ("written", "proposed"),
    ], out
    space.landed()
    space.unserved(import_key(new))
    assert _pending(space, import_key(new))["memory_key"] == import_key(new)
    again = space.call("memory.import", body, "bot")
    assert [(r["outcome"], r["reason"]) for r in again["results"]] == [
        ("refused", "review_required"),
        ("skipped", "proposed"),
    ], again
    listed = space.call("memory.proposals", {}, "alice")
    assert [p["memory_key"] for p in listed["proposals"]] == [import_key(new)]


# ------------------------------------------------------------------ under load


async def test_an_extraction_over_a_thousand_candidates_under_the_policy_finishes(
    notes: None, space: _Space, connected: Any
) -> None:
    """Twelve deferred jobs of ninety candidates each, two of each job over keys that
    hold facts, every job delivered twice. Fails when a skipped key stops a job, when a
    delivery fails, when a new key holds more than one proposal, when a fact changed,
    or when a row of the service account is served."""
    jobs, facts, held_of_job = 12, 90, 2
    served_statuses = ("active", "conflicted")

    def _sentence(job: int, n: int) -> str:
        words = " ".join(uuid.uuid4().hex[i : i + 8] for i in (0, 8, 16, 24))
        return f"Note note_j{job}n{n} reads {words}."

    held = {
        f"note_j{job}n{n}": f"accepted {uuid.uuid4().hex} {uuid.uuid4().hex}"
        for job in range(jobs)
        for n in range(held_of_job)
    }
    seeded = _bulk(space, _entries(*held.items()), "alice")
    assert all(r["version"] for r in seeded["written"]), seeded
    last = list(held)[-1]
    await asyncio.to_thread(space.serves, last, held[last])
    before = await _versions(connected, space.org)
    assert len(before) == len(held)
    space.turn("independent")
    for job in range(jobs):
        text = " ".join(_sentence(job, n) for n in range(facts))
        await asyncio.to_thread(_say, space, "bot", text)

    written = await _replay(space, times=2)
    assert len(written) == 2 * jobs
    assert await _queue_states(connected, space.org) == ["done"] * jobs

    await asyncio.to_thread(space.landed)
    after = await _versions(connected, space.org)
    assert {k: v for k, v in after.items() if k in before} == before, "a fact changed"
    new = {key for key, _id in after if key not in held and key != "notes/private"}
    own = [key for key, _id in after if key in new]
    assert len(own) == len(new), "a new key holds more than one row"
    assert len(new) == jobs * (facts - held_of_job)
    served = sorted(
        k for (k, _id), (_v, status) in after.items() if k in new and status in served_statuses
    )
    assert served == [], served
    assert {status for (k, _id), (_v, status) in after.items() if k in new} <= {
        "proposed",
        "duplicate",
    }
