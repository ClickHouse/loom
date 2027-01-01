"""`chat-app serve`, `check-config`, `replay` and `forget`, in text and under `--json`."""

from __future__ import annotations

import asyncio
import json
import signal
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from conftest import T0, Backend, eventually, free_port
from fake_loom import FakeLoom
from loom_chat_app import cli
from loom_chat_app.adapters import testing
from loom_chat_app.adapters.base import PlatformEvent
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.store.base import NewTurn, Store, turn_id


def new(key: str, requester: str = "member-1", workspace: str = "workspace-1") -> NewTurn:
    return NewTurn(
        turn_id("testing", workspace, "channel-1", key),
        "testing",
        workspace,
        "channel-1",
        key,
        key,
        requester,
        "direct",
        T0,
    )


async def dead(store: Store, *turns: NewTurn) -> None:
    for t in turns:
        assert await store.put(t)
        assert await store.pick_stored("a", 30) is not None
        to = await store.requeue(
            t.turn_id, "a", to="stored", counted=True, delay_s=0, reason="loom_5xx", max_attempts=1
        )
        assert to == "dead"


class Command:
    def __init__(
        self,
        store: dict[str, Any],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        fake_loom: FakeLoom,
    ):
        token = tmp_path / "token"
        token.write_text("token-1")
        self.path = tmp_path / "config.yaml"
        self.config = {
            "loom": {
                "url": fake_loom.url,
                "org": "acme",
                "namespace": "handbook",
                "token_file": str(token),
                "session_protection_dir": str(tmp_path / "session-protection"),
            },
            "platform": {"adapter": "testing"},
            "store": store,
            "identity": {"email_domains": ["example.com"]},
            "readiness": {"status_file": str(tmp_path / "ready.json")},
        }
        self.capsys = capsys

    def run(self, *argv: str) -> tuple[int, str, str]:
        """The command in this thread, on an event loop of its own, as from a shell."""
        self.path.write_text(yaml.safe_dump(self.config))
        self.capsys.readouterr()
        code = cli.main(["--config", str(self.path), *argv])
        out, err = self.capsys.readouterr()
        return code, out, err

    async def __call__(self, *argv: str) -> tuple[int, str, str]:
        return await asyncio.to_thread(self.run, *argv)

    def start(self, *argv: str) -> subprocess.Popen[str]:
        """The command in a process of its own, as a service manager runs it."""
        self.path.write_text(yaml.safe_dump(self.config))
        return subprocess.Popen(
            [sys.executable, "-m", "loom_chat_app.cli", "--config", str(self.path), *argv],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )


@pytest.fixture
def command(
    backend: Backend, tmp_path: Path, capsys: pytest.CaptureFixture[str], fake_loom: FakeLoom
) -> Command:
    if backend.kind == "embedded":
        return Command({"embedded_file": str(backend.path)}, tmp_path, capsys, fake_loom)
    dsn = tmp_path / "dsn"
    dsn.write_text(backend.dsn)
    return Command({"dsn_file": str(dsn)}, tmp_path, capsys, fake_loom)


async def test_replay_lists_dead_turns_and_counts_them(store: Store, command: Command) -> None:
    await dead(store, new("m1"), new("m2"), new("m3"))
    code, out, _ = await command("replay", "--list", "--limit", "2")
    lines = out.splitlines()
    assert code == 0 and len(lines) == 3
    assert "testing/workspace-1/channel-1  attempts 1  max_attempts" in lines[0]
    assert lines[-1] == "2 of 3 dead turns"
    code, out, _ = await command("--json", "replay", "--list", "--limit", "2")
    rows = [json.loads(line) for line in out.splitlines()]
    assert code == 0 and rows[-1] == {"shown": 2, "total": 3}
    assert set(rows[0]) == {
        "turn_id",
        "platform",
        "workspace",
        "conversation",
        "attempts",
        "reason",
        "updated_at",
    }


async def test_replay_restarts_a_dead_turn_once(store: Store, command: Command) -> None:
    q = new("m1")
    await dead(store, q)
    assert await command("replay", q.turn_id) == (0, f"replayed {q.turn_id}\n", "")
    turn = await store.turn(q.turn_id)
    assert turn is not None and (turn.state, turn.attempts) == ("stored", 0)
    code, out, err = await command("--json", "replay", q.turn_id)
    assert (code, out) == (1, "")
    assert json.loads(err) == {"error": "no_dead_turn", "turn_id": q.turn_id}
    assert await command("replay", "unknown") == (1, "", "no dead turn unknown\n")


async def test_forget_deletes_a_persons_turns(store: Store, command: Command) -> None:
    for t in (new("m1", "member-9"), new("m2", "member-9", "workspace-2"), new("m3")):
        assert await store.put(t)
    code, out, _ = await command(
        "--json", "forget", "--person", "member-9", "--workspace", "workspace-2"
    )
    assert (code, json.loads(out)) == (0, {"turns": 1, "feedback": 0, "grants": 0, "prompts": 0})
    assert await command("forget", "--person", "member-9") == (
        0,
        "forgot 1 turn, 0 feedback rows, 0 grant rows and 0 prompt rows\n",
        "",
    )
    assert await store.turn(new("m3").turn_id) is not None


async def test_forget_deletes_a_members_grants_and_prompts(store: Store, command: Command) -> None:
    now = datetime.now(UTC)
    week = timedelta(days=7)
    await store.grant_put(
        "testing", "workspace-1", "U1", {"grant:alice@example.com": "g1"}, (), now
    )
    both = {"grant:bob@example.com": "g2", "verifier:bob@example.com": "v2"}
    await store.grant_put("testing", "workspace-1", "U2", both, (), now)
    for kind, target in (("consent", "consent"), ("connect", "source-1")):
        assert await store.claim_prompt("testing", "workspace-1", "U2", kind, target, week, now)
    assert await command("forget", "--person", "U1") == (
        0,
        "forgot 0 turns, 0 feedback rows, 1 grant row and 0 prompt rows\n",
        "",
    )
    assert await command("forget", "--person", "U2") == (
        0,
        "forgot 0 turns, 0 feedback rows, 2 grant rows and 2 prompt rows\n",
        "",
    )
    assert await store.grant_get("testing", "workspace-1", "U2", list(both)) == {}
    await store.grant_put(
        "testing", "workspace-1", "U1", {"grant:alice@example.com": "g1"}, (), now
    )
    code, out, _ = await command("--json", "forget", "--person", "U1")
    assert (code, json.loads(out)) == (0, {"turns": 0, "feedback": 0, "grants": 1, "prompts": 0})
    assert await store.grant_get("testing", "workspace-1", "U1", ["grant:alice@example.com"]) == {}


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
async def test_serve_runs_on_the_embedded_store_until_sigterm(
    store: Store, command: Command
) -> None:
    # The question of this turn is not on the platform, so a serving replica settles the
    # turn without asking Loom.
    q = new("m1")
    assert await store.put(q)
    serving = command.start("serve")
    try:

        async def settled() -> bool:
            turn = await store.turn(q.turn_id)
            return turn is not None and (turn.state, turn.reason) == ("failed", "question_gone")

        await eventually(settled, 30)
        status = json.loads((command.path.parent / "ready.json").read_text())
        assert (status["ready"], status["failures"]) == (True, [])
        serving.send_signal(signal.SIGTERM)
        out, err = serving.communicate(timeout=30)
    finally:
        if serving.poll() is None:
            serving.kill()
            serving.communicate()
    assert (serving.returncode, out) == (0, "")
    lines = [json.loads(line) for line in err.splitlines()]
    assert "turn_settled" in [line["event"] for line in lines]
    assert [line for line in lines if line["level"] != "info"] == []


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
async def test_serve_answers_the_consent_callback_until_sigterm(
    command: Command, delegation_config: ChatAppConfig
) -> None:
    port = free_port()
    command.config["loom"] = delegation_config.loom.model_dump(mode="json", exclude_unset=True)
    delegation = delegation_config.delegation.model_dump(mode="json", exclude_unset=True)
    command.config["delegation"] = {**delegation, "callback": {"port": port}}
    serving = command.start("serve")
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as browser:

            async def answered() -> bool:
                try:
                    r = await browser.get(delegation_config.delegation.callback.path)
                except httpx.ConnectError:
                    return False
                return r.status_code == 400  # a link with no state has expired

            await eventually(answered, 30)
        # The drain stops the callback too, so the process ends well within the grace.
        serving.send_signal(signal.SIGTERM)
        out, err = serving.communicate(timeout=30)
    finally:
        if serving.poll() is None:
            serving.kill()
            serving.communicate()
    assert (serving.returncode, out) == (0, "")
    lines = [json.loads(line) for line in err.splitlines()]
    assert {"level": "info", "event": "delegation_callback", "outcome": "expired"} in lines
    assert [line for line in lines if line["level"] != "info"] == []


def test_serve_exits_4_when_the_platform_s_events_end(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    fake_loom: FakeLoom,
) -> None:
    # A sync test: `serve` runs in the main thread, the one that may set signal handlers.
    async def ended(self: MemoryPlatform) -> AsyncIterator[PlatformEvent]:
        for event in ():  # the platform's connection closed: the stream ends
            yield event

    monkeypatch.setattr(MemoryPlatform, "events", ended)
    command = Command({"embedded_file": str(tmp_path / "turns.db")}, tmp_path, capsys, fake_loom)
    code, out, err = command.run("serve")
    assert (code, out) == (4, "")
    lines = [json.loads(line) for line in err.splitlines()]
    assert [line for line in lines if line["level"] != "info"] == [
        {"level": "error", "event": "intake_ended", "error": "IntakeEnded"}
    ]


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
async def test_serve_refuses_a_bad_config_without_its_value(command: Command) -> None:
    command.config["loom"]["url"] = "not-a-url-7f3a"
    code, out, err = await command("serve")
    assert (code, out) == (2, "")
    assert err.startswith("config refused: invalid_value at loom.url")
    assert "not-a-url-7f3a" not in err
    code, out, err = await command("--json", "serve")
    assert (code, out) == (2, "")
    assert json.loads(err) == {"refused": "invalid_value", "key": "loom.url"}


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
async def test_serve_refuses_an_adapter_that_names_itself_otherwise(
    command: Command, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(testing, "factory", lambda cfg: MemoryPlatform(name="elsewhere"))
    code, out, err = await command("--json", "serve")
    assert (code, out) == (2, "")
    assert json.loads(err) == {"refused": "unknown_adapter", "key": "platform.adapter"}


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
async def test_check_config_says_ok_or_why_not_without_the_value(command: Command) -> None:
    assert await command("check-config") == (0, "ok\n", "")
    code, out, err = await command("--json", "check-config")
    assert (code, json.loads(out), err) == (0, {"ok": True}, "")
    command.config["limits"] = {"inflight_per_replica": 0}
    command.config["loom"]["namespace"] = "secret-ns-4b1d"
    code, out, err = await command("check-config")
    assert (code, out) == (2, "")
    assert err.startswith("config refused: out_of_bounds at limits.inflight_per_replica")
    code, out, err = await command("--json", "check-config")
    assert (code, out) == (2, "")
    assert json.loads(err) == {"refused": "out_of_bounds", "key": "limits.inflight_per_replica"}
    assert "secret-ns-4b1d" not in err


def test_check_config_takes_no_positional_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exited:
        cli.main(["check-config", str(tmp_path / "config.yaml")])
    assert exited.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
async def test_serve_refuses_at_start_what_loom_says_it_cannot_serve(
    command: Command, fake_loom: FakeLoom
) -> None:
    fake_loom.capabilities = {"audit_reads_required": "bots"}
    command.config["identity"] = {"unmapped": "service"}
    code, out, err = await command("--json", "serve")
    assert (code, out) == (2, "")
    assert json.loads(err) == {
        "refused": "unmapped_service_refused",
        "key": "identity.unmapped",
        "reason": "audit_reads_required",
    }
    code, out, err = await command("serve")
    assert (code, out) == (2, "")
    assert err.startswith(
        "config refused: unmapped_service_refused at identity.unmapped: audit_reads_required: "
    )


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
@pytest.mark.parametrize("argv", [("replay", "--list"), ("serve",)])
async def test_an_unreachable_store_exits_3(
    command: Command, tmp_path: Path, argv: tuple[str, ...]
) -> None:
    dsn = tmp_path / "unreachable"
    dsn.write_text("postgresql://chat:chat@127.0.0.1:1/chat")
    command.config["store"] = {"dsn_file": str(dsn)}
    code, out, err = await command("--json", *argv)
    assert (code, out) == (3, "")
    assert json.loads(err)["error"] == "store_unavailable"


def test_preview_prints_an_entry_as_the_named_adapter_posts_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = ["preview", "answer", "--adapter", "slack", "--var", "answer=Ask <!here>"]
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    shown = json.loads(out)
    assert out == json.dumps(shown, indent=2, sort_keys=True) + "\n"
    # The answer previews as the messages a live answer posts.
    [part] = shown["parts"]
    assert part["blocks"][0] == {
        "type": "section",
        "text": {"type": "mrkdwn", "text": "Ask &lt;!here&gt;", "verbatim": True},
    }
    assert (part["unfurl_links"], part["unfurl_media"], part["parse"]) == (False, False, "none")
    assert cli.main(["--json", "preview", "unmapped", "--adapter", "testing"]) == 0
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    assert json.loads(out) == {
        "text": "I can't tell who you are, so I can't answer. For help: #help."
    }


@pytest.mark.parametrize(
    ("argv", "error"),
    [
        (["preview", "answer", "--adapter", "nope"], "no_adapter"),
        (["preview", "nope", "--adapter", "testing"], "no_entry_or_var"),
        (["preview", "answer", "--adapter", "testing", "--var", "colour=red"], "no_entry_or_var"),
    ],
)
def test_preview_of_an_unknown_adapter_entry_or_var_exits_1(
    capsys: pytest.CaptureFixture[str], argv: list[str], error: str
) -> None:
    assert cli.main(["--json", *argv]) == 1
    out, err = capsys.readouterr()
    assert (out, json.loads(err)["error"]) == ("", error)


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
async def test_preview_with_no_adapter_named_uses_the_config_s(command: Command) -> None:
    code, out, _ = await command("--json", "preview", "unavailable", "--var", "request_id=r-1")
    assert code == 0
    assert json.loads(out) == {
        "text": "The assistant is unavailable right now; try again in a minute.\nRequest r-1"
    }
