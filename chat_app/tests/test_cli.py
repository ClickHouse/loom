"""`chat-app replay` and `chat-app forget`, in text and under `--json`."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import T0, Backend
from loom_chat_app import cli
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
        "mention",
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
    def __init__(self, backend: Backend, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        token = tmp_path / "token"
        token.write_text("token-1")
        store: dict[str, Any] = {"embedded_file": str(backend.path)}
        if backend.kind == "postgres":
            dsn = tmp_path / "dsn"
            dsn.write_text(backend.dsn)
            store = {"dsn_file": str(dsn)}
        self.path = tmp_path / "config.yaml"
        self.config = {
            "loom": {
                "url": "https://loom.example.com",
                "org": "acme",
                "namespace": "handbook",
                "token_file": str(token),
            },
            "platform": {"adapter": "testing"},
            "store": store,
        }
        self.capsys = capsys

    async def __call__(self, *argv: str) -> tuple[int, str, str]:
        self.path.write_text(yaml.safe_dump(self.config))
        self.capsys.readouterr()
        # The command runs its own event loop, as from a shell.
        code = await asyncio.to_thread(cli.main, ["--config", str(self.path), *argv])
        out, err = self.capsys.readouterr()
        return code, out, err


@pytest.fixture
def command(backend: Backend, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Command:
    return Command(backend, tmp_path, capsys)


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
    assert (code, json.loads(out)) == (0, {"turns": 1, "feedback": 0})
    assert await command("forget", "--person", "member-9") == (
        0,
        "forgot 1 turn and 0 feedback rows\n",
        "",
    )
    assert await store.turn(new("m3").turn_id) is not None


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
async def test_an_unreachable_store_exits_3(command: Command, tmp_path: Path) -> None:
    dsn = tmp_path / "unreachable"
    dsn.write_text("postgresql://chat:chat@127.0.0.1:1/chat")
    command.config["store"] = {"dsn_file": str(dsn)}
    code, out, err = await command("--json", "replay", "--list")
    assert (code, out) == (3, "")
    assert json.loads(err)["error"] == "store_unavailable"
