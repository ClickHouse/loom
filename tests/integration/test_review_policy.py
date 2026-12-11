"""A namespace's review rule against running servers: with `review_policy` set to
`independent`, new shared memory from a service account is refused with 403 at the
commit, on every route and through every process, and nothing of it is stored; a
person's write, a private-scope write and a rewrite that keeps the served content are
stored. Only a person turns the rule on or off, and only on a server that requires
sign-in.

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
from server.memory.api.models_crud import MemoryDeleteInput, MemoryRestoreInput, MemorySetInput
from server.memory.app.restore import handle_memory_restore
from server.memory.app.write import handle_memory_set
from server.memory.domain import review_policy
from server.memory.store import pg_memory, pg_publish, review_gate
from tests.integration._eventually import wait_until
from tests.integration._memory import retire_reversibly
from tests.integration._resources import past_rate_limit, unique_org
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


def _stored_keys(ch_client: Any, org: str) -> set[str]:
    rows = ch_client.query(
        "SELECT DISTINCT memory_key FROM loom.memory WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    return {str(r[0]) for r in rows}


# --------------------------------------------------------------------- the refusal


def test_a_service_accounts_new_shared_content_is_refused_and_nothing_is_stored(
    space: _Space, ch_client: Any
) -> None:
    """Fails when a service account stores new shared content under the rule through
    `memory.set`, `memory.bulk_set` or `memory.update_by_id`, or when a refused write
    leaves a row."""
    space.turn("independent")
    wrote = space.set("facts/owned", "written by a person", "alice")
    assert wrote.status_code == 200, wrote.text
    owned = space.serves("facts/owned", "written by a person")
    space.landed()

    _review_required(space.set("facts/new", "from a bot", "bot"))
    _review_required(space.set("facts/owned", "revised by a bot", "bot"))
    _review_required(
        space.post(
            "memory.bulk_set",
            {"agent": AGENT, "entries": [{"memory_key": "facts/bulk", "value": "from a bot"}]},
            "bot",
        )
    )
    _review_required(
        space.post(
            "memory.update_by_id",
            {"memory_id": owned["memory_id"], "value": "revised by id by a bot"},
            "bot",
        )
    )

    space.landed()
    assert space.get("facts/new")["found"] is False
    assert space.get("facts/bulk")["found"] is False
    assert space.get("facts/owned")["value"] == "written by a person"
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
    # A pin that brings another value is new content.
    _review_required(space.post("memory.pin", {**same, "value": "pinned by a bot"}, "bot"))


def test_after_one_process_turns_the_policy_on_the_next_write_through_another_is_refused(
    space: _Space,
) -> None:
    """Fails when a write through one server is stored after another server answered the
    turn-on: the rule is read at every commit, never from a process's cache."""
    assert space.register().json()["review_policy"] == "off"
    assert space.set("facts/before", "from a bot", "bot").status_code == 200
    space.turn("independent")
    _review_required(space.set("facts/after", "from a bot", "bot"))
    assert space.rule() == space.rule(base=space.strict) == "independent"
    listed = space.call("namespace.list", {}, "owner")["rows"]
    assert [r["review_policy"] for r in listed if r["namespace"] == NS] == ["independent"]
    space.turn("off")
    assert space.set("facts/after", "from a bot", "bot").status_code == 200
    space.serves("facts/after", "from a bot")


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
    _review_required(space.set("facts/new", "from a bot", "bot"))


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
        _review_required(space.set("facts/new", "from a bot", "bot", namespace=namespace))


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


async def test_writes_racing_the_turn_on_are_never_served_after_it(space: _Space) -> None:
    """Fifty service account writes while a person turns the rule on through another
    server. Fails when a write that began after the turn-on answered is stored, when a
    refused write is served, or when a write that answered 200 is lost."""
    writes, at_once, turn_on_after = 50, 8, 12
    assert space.register().status_code == 200
    headers = {"Authorization": f"Bearer {space.tokens['bot']}"}
    gate = asyncio.Semaphore(at_once)
    answered = asyncio.Event()
    rule_on = asyncio.Event()
    done = 0
    turned_on_at: list[float] = []
    # key -> (when its last send began, its status)
    sent: dict[str, tuple[float, int]] = {}
    # key -> the answer of a write that was neither stored nor refused by the rule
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
            sent[key] = (began, r.status_code)
            if r.status_code == 403:
                _review_required(r)
            elif r.status_code != 200:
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
    # other answer is neither a store nor the rule's refusal.
    assert set(unstored.values()) <= {"ADMISSION_CONTENDED", "PROJECTION_BEHIND"}, unstored
    late = {key for key, (began, _) in sent.items() if began > turned_on}
    assert late, "no write began after the turn-on answered"
    after = {sent[key][1] for key in late}
    assert 200 not in after and 403 in after, ({k: sent[k] for k in late}, unstored)
    stored = {key for key, (_, status) in sent.items() if status == 200}
    assert stored, "no write was stored before the turn-on"
    for key in sorted(stored):
        await asyncio.to_thread(space.serves, key, f"value {key.removeprefix('race/')}")
    for key in sorted(set(sent) - stored):
        assert space.get(key)["found"] is False, key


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
    _review_required(space.set("facts/new", "from a bot", "bot"))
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
