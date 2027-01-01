"""`loom content shard add` (server/knowledge/app/content_shard_add.py, server/cli/content.py)
with no stores: what a run refuses against the registry, a run that names a registered shard
registering nothing, a new warehouse registered first, the shard's tables made on the writer
service before the shard is registered, the command's argument refusals, and the shard
clients a command reached closed before its loop ends, each whatever another's close does
and even under a cut already due, and nothing awaited when there is none; `loom content
warehouse set` writing a warehouse's writer replicas on `--apply` alone. And of every `loom
content` command: its `--help` prints its help text, and the status help opens with a
sentence the CLI reference prints whole, with a word for each field a status prints.
tests/integration/test_content_directory_pg.py registers a shard on Postgres and ClickHouse."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal, cast
from unittest.mock import AsyncMock

import pytest

from server.cli import content as content_cli
from server.core import ch, content_directory, pg
from server.core.content_directory import Shard, ShardRefused, Warehouse
from server.core.schema import content_migrate
from server.core.sentence_cut import first_sentence
from server.knowledge.app import content_capacity, content_shard_add
from server.settings import settings

WRITER = "w-writer.internal:9440"
SEARCH = "w-search.internal:9440"
WAREHOUSES = {
    "pool": Warehouse("pool", WRITER, SEARCH),
    "acme-1": Warehouse("acme-1", WRITER, WRITER, cloud_service="svc-1"),
}
SHARDS = {
    1: Shard(1, "pooled", "", "pool", "pool_a", "active", 100),
    2: Shard(2, "dedicated", "acme", "acme-1", "acme_a", "active", 200),
}


@pytest.fixture(autouse=True)
def registry(monkeypatch: pytest.MonkeyPatch) -> None:
    async def read() -> content_directory._Registry:
        return content_directory._Registry(0, 0.0, dict(SHARDS), dict(WAREHOUSES))

    monkeypatch.setattr(content_directory, "registry", read)


async def test_a_dedicated_shard_takes_the_target_size_setting_unless_one_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "content_shard_target_bytes", 4096)
    run = await content_shard_add.plan("acme-1", "acme_b", org="acme")
    assert (run.kind, run.org, run.target_bytes, run.registers_warehouse, run.shard) == (
        "dedicated",
        "acme",
        4096,
        False,
        0,
    )
    named = await content_shard_add.plan("pool", "pool_b", target_bytes=10)
    assert (named.kind, named.org, named.target_bytes) == ("pooled", "", 10)


@pytest.mark.parametrize(
    ("warehouse", "database", "org", "services", "refusal"),
    [
        ("new-1", "x_a", "acme", {}, "not registered: name its --writer"),
        ("pool", "pool_b", "", {"writer": "other:9440"}, "registered with other services"),
        ("pool", "pool_b", "", {"writer": WRITER}, "registered with other services"),
        ("pool", "pool_b", "acme", {}, "never both"),
        ("acme-1", "acme_b", "globex", {}, "another org's"),
        ("acme-1", "acme_b", "", {}, "never both"),
        ("pool", "pool_a", "acme", {}, "already holds a shard in that database"),
        ("pool", "Bad-Name", "", {}, "database name"),
        # What `register_warehouse` refuses, refused before anything is written.
        ("new-1", "x_a", "", {"writer": "writer-without-port"}, "endpoint is host:port"),
        ("new-1", "x_a", "", {"writer": WRITER, "search": "s"}, "endpoint is host:port"),
    ],
)
async def test_a_run_refuses_what_the_registry_refuses(
    warehouse: str, database: str, org: str, services: dict[str, Any], refusal: str
) -> None:
    with pytest.raises(ShardRefused, match=refusal):
        await content_shard_add.plan(warehouse, database, org=org, **services)


async def test_a_run_may_name_a_registered_warehouses_own_services() -> None:
    run = await content_shard_add.plan(
        "acme-1", "acme_b", org="acme", writer=WRITER, cloud_service="svc-1"
    )
    assert (run.registers_warehouse, run.shard) == (False, 0)
    pooled = await content_shard_add.plan("pool", "pool_b", writer=WRITER, search=SEARCH)
    assert pooled.registers_warehouse is False


async def test_a_run_that_names_a_registered_shard_registers_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await content_shard_add.plan("acme-1", "acme_a", org="acme", target_bytes=7)
    assert (run.shard, run.target_bytes) == (2, 200)

    async def refused(*args: Any, **kw: Any) -> None:
        raise AssertionError("nothing is written")

    monkeypatch.setattr(content_directory, "register_shard", refused)
    monkeypatch.setattr(content_migrate, "apply_at", refused)
    assert await content_shard_add.add(run) == run


async def test_a_new_warehouse_is_registered_then_the_tables_made_then_the_shard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done: list[tuple[Any, ...]] = []

    @asynccontextmanager
    async def writing() -> AsyncIterator[str]:
        yield "w"

    async def register_warehouse(w: str, name: str, writer: str, search: str, **kw: Any) -> None:
        done.append(("warehouse", name, writer, search, kw["cloud_service"]))
        WAREHOUSES[name] = Warehouse(name, writer, search, cloud_service=kw["cloud_service"])

    async def apply_at(host: str, port: int, database: str) -> list[str]:
        done.append(("tables", host, port, database))
        return []

    async def register_shard(w: str, *args: Any, shard_id: int) -> int:
        done.append(("shard", *args, shard_id))
        return shard_id or 9

    monkeypatch.setattr(content_directory, "writing", writing)
    monkeypatch.setattr(content_directory, "register_warehouse", register_warehouse)
    monkeypatch.setattr(content_directory, "register_shard", register_shard)
    monkeypatch.setattr(content_migrate, "apply_at", apply_at)
    try:
        run = await content_shard_add.plan(
            "globex-1", "globex_a", org="globex", target_bytes=50, writer="g:9440"
        )
        assert (run.registers_warehouse, run.search) == (True, "g:9440")
        added = await content_shard_add.add(run)
    finally:
        WAREHOUSES.pop("globex-1", None)
    assert done == [
        ("warehouse", "globex-1", "g:9440", "g:9440", ""),
        ("tables", "g", 9440, "globex_a"),
        ("shard", "dedicated", "globex", "globex-1", "globex_a", 50, 0),
    ]
    assert added.as_dict() == {
        "warehouse": "globex-1",
        "database": "globex_a",
        "kind": "dedicated",
        "org": "globex",
        "target_bytes": 50,
        "registers_warehouse": True,
        "writer": "g:9440",
        "search": "g:9440",
        "cloud_service": "",
        "shard": 9,
        "shard_id": 0,
    }


async def test_a_shard_another_cell_registered_keeps_its_id_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--shard` registers the shard under the id another cell gave it; a shard registered
    here under another id, an id this registry holds and one with this cell's number are
    refused."""
    registered: list[int] = []

    async def register_shard(w: Any, *args: Any, shard_id: int) -> int:
        registered.append(shard_id)
        return shard_id

    @asynccontextmanager
    async def writing() -> AsyncIterator[str]:
        yield "w"

    monkeypatch.setattr(content_directory, "writing", writing)
    monkeypatch.setattr(content_directory, "register_shard", register_shard)
    monkeypatch.setattr(content_migrate, "apply_at", AsyncMock(return_value=[]))
    monkeypatch.setattr(settings, "cell_number", 2)
    theirs = (4 << 48) | 3
    run = await content_shard_add.plan("pool", "pool_b", shard_id=theirs)
    assert (await content_shard_add.add(run)).shard == theirs
    assert registered == [theirs]
    with pytest.raises(ShardRefused, match="registered here as shard 1"):
        await content_shard_add.plan("pool", "pool_a", shard_id=theirs)
    with pytest.raises(ShardRefused, match="shard 2 is registered here already"):
        await content_shard_add.plan("pool", "pool_b", shard_id=2)
    with pytest.raises(ShardRefused, match="carries this cell's number"):
        await content_shard_add.plan("pool", "pool_b", shard_id=(2 << 48) | 5)


def _args(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    content_cli._add_content_parser(parser.add_subparsers())
    return parser.parse_args(["content", "shard", "add", *argv])


@pytest.mark.parametrize(
    ("argv", "refusal"),
    [
        (("--dedicated",), "--dedicated names its --org"),
        (("--org", "acme"), "--dedicated names its --org"),
        (("--search", "s:1"), "describe the warehouse --writer registers"),
        (("--cloud-service", "svc"), "describe the warehouse --writer registers"),
        (("--target-bytes", "-1"), "a size in bytes"),
        (("--shard", "-1"), "the id another cell gave the shard"),
    ],
)
def test_the_command_refuses_arguments_that_do_not_go_together(
    argv: tuple[str, ...], refusal: str, capsys: pytest.CaptureFixture[str]
) -> None:
    args = _args("--warehouse", "w", "--database", "d", *argv)
    assert args.func(args) == 2
    assert refusal in capsys.readouterr().err


def test_the_commands_refuse_outside_the_postgres_authority(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    args = _args("--warehouse", "w", "--database", "d")
    assert (args.dry_run, args.func(args)) == (True, 2)
    parser = argparse.ArgumentParser()
    content_cli._add_content_parser(parser.add_subparsers())
    status = parser.parse_args(["content", "status"])
    assert status.func(status) == 2
    assert capsys.readouterr().err.count("only under the Postgres authority") == 2


def _warehouse_set(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    content_cli._add_content_parser(parser.add_subparsers())
    return parser.parse_args(["content", "warehouse", "set", "--warehouse", "pool", *argv])


def test_warehouse_set_records_the_writer_replicas_on_apply_and_prints_them_on_a_dry_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a dry run writes, `--apply` does not, or the count recorded before is not
    printed."""
    written: list[tuple[str, int]] = []

    async def set_writer_replicas(w: Any, name: str, replicas: int) -> None:
        written.append((name, replicas))

    @asynccontextmanager
    async def writing() -> AsyncIterator[str]:
        yield "w"

    def run_connected(run: Any, **_kw: Any) -> int:
        return asyncio.run(run(None))

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(content_directory, "writing", writing)
    monkeypatch.setattr(content_directory, "set_writer_replicas", set_writer_replicas)
    monkeypatch.setattr(content_cli, "run_connected", run_connected)
    dry = _warehouse_set("--writer-replicas", "2")
    assert dry.func(dry) == 0 and written == []
    printed = json.loads(capsys.readouterr().out)
    assert printed == {"warehouse": "pool", "writer_replicas": 2, "was": 1}
    applied = _warehouse_set("--writer-replicas", "2", "--apply")
    assert applied.func(applied) == 0 and written == [("pool", 2)]
    # A warehouse not registered is refused before anything is written.
    unknown = _warehouse_set("--writer-replicas", "2", "--apply")
    unknown.warehouse = "elsewhere"
    assert unknown.func(unknown) == 1 and written == [("pool", 2)]
    assert "warehouse elsewhere is not registered" in capsys.readouterr().err


def test_warehouse_set_refuses_no_replica_and_the_clickhouse_authority(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    none = _warehouse_set("--writer-replicas", "0")
    assert none.func(none) == 2 and "--writer-replicas is 1 or more" in capsys.readouterr().err
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    args = _warehouse_set("--writer-replicas", "2")
    assert args.func(args) == 2
    assert "only under the Postgres authority" in capsys.readouterr().err


def _content_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="loom")
    content_cli._add_content_parser(root.add_subparsers())
    return root


def _listed_helps() -> dict[str, str]:
    """Each `loom content` command, by the words typed after `loom`, with the help its group
    lists it under; '' for a command registered with none."""
    found: dict[str, str] = {}

    def walk(parser: argparse.ArgumentParser, words: str) -> None:
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                listed = {a.dest: a.help or "" for a in action._choices_actions}
                for name, child in action.choices.items():
                    found[words + name] = listed.get(name, "")
                    walk(child, f"{words}{name} ")

    walk(_content_parser(), "")
    assert found, "the walk found no `loom content` command"
    return found


_HELPS = _listed_helps()


def _unspaced(text: str) -> str:
    """`text` with no white space: argparse wraps a help, also at a hyphen."""
    return "".join(text.split())


@pytest.mark.parametrize("command", sorted(_HELPS))
def test_each_command_prints_its_help_text_under_help(
    command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a `loom content` command is registered with a `help` and no
    `description`: its group lists the help, and its own `--help` prints usage and options
    alone."""
    with pytest.raises(SystemExit) as done:
        _content_parser().parse_args([*command.split(), "--help"])
    assert done.value.code == 0
    assert _HELPS[command], f"loom {command} is registered with no help"
    assert _unspaced(_HELPS[command]) in _unspaced(capsys.readouterr().out)


# The words the first sentence of the status help has for each field a status prints
# (`content_capacity.Status`).
_SAID = {
    "shards": "load",
    "dedicated_chunks": "a tenth of a shard's chunks",
    "due": "orgs",
    "spread": "namespaces",
    "pooled_full": "sets",
    "full": "sets",
    "stale": "stale",
    "unread": "did not answer",
}


def test_the_status_help_opens_with_a_sentence_the_cli_reference_prints_whole() -> None:
    """Fails when the first sentence of the status help is longer than the summary the CLI
    reference prints of a command (docs/reference/cli.md, `first_sentence`), or has no word
    for a field a status prints: the row then tells of some of its lists."""
    summary = first_sentence(_HELPS["content status"])
    assert not summary.endswith("…"), summary
    printed = {field.name for field in dataclasses.fields(content_capacity.Status)}
    assert printed == set(_SAID), "a status prints a field `_SAID` has no word for"
    for field, said in _SAID.items():
        assert said in summary, f"the summary has no {said!r} for `{field}`: {summary}"


class _ShardClose:
    """A shard client whose close records its start and its end, fails, or waits until
    it is cut."""

    def __init__(
        self, name: str, events: list[str], how: Literal["ends", "fails", "hangs"] = "ends"
    ) -> None:
        self.name, self.events, self.how, self.connected = name, events, how, True

    async def disconnect(self) -> None:
        self.events.append(f"start {self.name}")
        if self.how == "fails":
            raise OSError("closing failed")
        if self.how == "hangs":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.events.append(f"cut {self.name}")
                raise
        self.events.append(f"end {self.name}")


async def test_a_command_closes_the_shard_clients_it_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`run_connected`'s disconnect closes the content shard clients a run opened, before
    its loop ends, and the cell's client even when closing them fails."""
    from server.cli import _ch

    events: list[str] = []
    monkeypatch.setattr(pg, "close_pool", AsyncMock())
    shards = {("w", 1, "a"): _ShardClose("a", events), ("w", 1, "b"): _ShardClose("b", events)}
    monkeypatch.setattr(ch, "_content_shards", shards)
    await _ch.disconnect(cast(Any, _ShardClose("cell", events)))
    closed_all = ["start a", "end a", "start b", "end b", "start cell", "end cell"]
    assert (events, ch._content_shards) == (closed_all, {})
    events.clear()
    monkeypatch.setattr(ch, "_content_shards", {("w", 1, "a"): _ShardClose("a", events, "fails")})
    with pytest.raises(OSError):
        await _ch.disconnect(cast(Any, _ShardClose("cell", events)))
    assert events == ["start a", "start cell", "end cell"]


async def test_a_shard_client_close_that_fails_leaves_none_of_the_others_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    shards = {
        ("w", 1, "a"): _ShardClose("a", events, "fails"),
        ("w", 1, "b"): _ShardClose("b", events),
    }
    monkeypatch.setattr(ch, "_content_shards", shards)
    with pytest.raises(OSError, match="closing failed"):
        await ch.disconnect_content_shard_clients()
    assert (events, ch._content_shards) == (["start a", "start b", "end b"], {})


async def test_a_cut_of_the_shard_clients_close_cuts_each_close_it_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    shards = {
        ("w", 1, "a"): _ShardClose("a", events, "hangs"),
        ("w", 1, "b"): _ShardClose("b", events),
    }
    monkeypatch.setattr(ch, "_content_shards", shards)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.2):
            await ch.disconnect_content_shard_clients()
    assert events == ["start a", "start b", "end b", "cut a"]


async def test_a_cut_already_due_still_starts_every_shard_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cut due before the close first waits still starts each close, and cuts it at its
    own wait, where a driver's cancelled close closes its connections."""
    events: list[str] = []
    shards = {
        ("w", 1, "a"): _ShardClose("a", events, "hangs"),
        ("w", 1, "b"): _ShardClose("b", events, "hangs"),
    }
    monkeypatch.setattr(ch, "_content_shards", shards)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0):
            await ch.disconnect_content_shard_clients()
    assert (events, ch._content_shards) == (["start a", "start b", "cut a", "cut b"], {})


async def test_no_shard_client_costs_no_loop_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """ClickHouse-only and chDB hold no shard client: the close ends on its first step."""
    monkeypatch.setattr(ch, "_content_shards", {})
    closing = ch.disconnect_content_shard_clients()
    with pytest.raises(StopIteration):
        closing.send(None)
