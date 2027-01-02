"""What the content cutover's copy would refuse, read without serving or writing
(server/knowledge/app/content_cutover_check.py): of main's waiting erasure rows an active
hold keeps, each the copy's rule refuses, by erasure with the holds that keep its documents
and the step that clears it, and each row no active hold covers as one the release leg has
not finished, read past the guard on main's document tables in one discovery of the
namespaces that hold a waiting row; a missing active pooled shard, a batch log table a
content writer does not start on, and an unset writer port or secret; nothing once the copy
ended. The check and the copy agree on each of the copy's refusal cases. Then `loom content
cutover check`'s answer and exit code, and `loom doctor`'s `content_cutover` line, which
prints the same sentences as warnings."""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import content as content_cli
from server.cli import doctor
from server.core import ch, content_directory, pg, shard_replaced_tables
from server.core.content_directory import Shard
from server.erasure.app import hold_waits
from server.knowledge.app import content_cutover, content_cutover_check, legal_holds
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.store import batch_logs
from server.knowledge.store import content_cutover as cutover_store
from server.settings import settings

ORG, NS = "acme", "docs"
POOLED = Shard(1, "pooled", "", "pool", "pool_a", "active", 1 << 40)
DEDICATED = Shard(2, "dedicated", ORG, "own", "own_a", "active", 1 << 40)
STEP = "(`knowledge.legal_hold.release`), and the release leg finishes the erasure"
PENDING = (
    "no active legal hold keeps, and the cell's release has not finished it: the release leg "
    "runs it on its next pass, and while it waits, the leg's log names why (`hold waits: "
    "erasure ... not finished`)"
)


def _erasure(n: int) -> uuid.UUID:
    return uuid.UUID(int=n)


def _wait(n: int, scope_type: str, uri: str, holds: Sequence[int] = (1,)) -> dict[str, Any]:
    """A waiting row of main's, of erasure `n`, as its read answers it."""
    return {
        "erasure_id": _erasure(n),
        "source_uri": uri,
        "source_name": "",
        "user_id": "-",
        "scope_type": scope_type,
        "hold_ids": list(holds),
    }


def _deployment(
    monkeypatch: pytest.MonkeyPatch,
    rows: Sequence[dict[str, Any]] = (),
    *,
    free: Sequence[int] = (),
    left: Sequence[int] = (),
    holds: Mapping[str, tuple[int, ...]] | None = None,
    copied: bool = False,
    shards: Sequence[Shard] = (POOLED,),
    engine: tuple[str, int] = ("SharedMergeTree", 0),
) -> list[dict[str, Any]]:
    """A deployment whose org acme's namespace docs, not verified yet, has main's waiting
    rows `rows`, of which no active hold covers those at the indexes `free`, which the
    cell's release ends, and those at `left`, whose release runner fails; `holds` the
    active holds of each address; the copy ended when
    `copied`; `shards` registered; the batch log table on `engine`; the writer port and
    secret set. A read of main's waits fails outside the guard's `migrating()`. Main's
    waiting rows, as the release leaves them."""
    waiting = list(rows)
    ended = [rows[i] for i in free]
    unheld = [rows[i] for i in (*free, *left)]

    async def record(name: str, key: str = "") -> str:
        assert (name, key) == (cutover_store.COPIED, "")
        return "2026-01-01T00:00:00+00:00" if copied else ""

    async def waiting_versions() -> dict[tuple[str, str], int]:
        # A namespace the copy does not take, with a waiting row of its own.
        return {(ORG, NS): 1, (ORG, "elsewhere"): 1} if waiting else {}

    async def namespaces_of(org: str) -> list[str]:
        assert org == ORG
        return [NS, "quiet"]

    async def verified(org: str) -> set[str]:
        assert org == ORG
        return set()

    async def guarded() -> None:
        await shard_replaced_tables.guard("SELECT * FROM loom.documents", None, None)

    async def read(org: str, namespace: str) -> list[dict[str, Any]]:
        assert (org, namespace) == (ORG, NS)
        await guarded()
        return list(waiting)

    async def free_rows(org: str, namespace: str, limit: int) -> list[dict[str, Any]]:
        assert (org, namespace, limit) == (ORG, NS, len(waiting))
        await guarded()
        # The release's read answers each erasure id as its text.
        return [{**r, "erasure_id": str(r["erasure_id"])} for r in waiting if r in unheld]

    async def run_released(_org: str, _namespace: str, **_: Any) -> hold_waits.Released:
        finished = [r for r in waiting if r in ended]
        waiting[:] = [r for r in waiting if r not in ended]
        failed = {str(rows[i]["erasure_id"]): "RuntimeError" for i in left}
        return hold_waits.Released(finished=len(finished), left=bool(failed), causes=failed)

    held = HeldSet({}, dict(holds or {}))

    async def held_set(_org: str, _namespace: str) -> HeldSet:
        return held

    async def held_documents(
        _org: str, _namespace: str, uris: Sequence[str], *, held: HeldSet
    ) -> dict[str, tuple[int, ...]]:
        return {u: held.docs[u] for u in uris if u in held.docs}

    async def registry() -> Any:
        return SimpleNamespace(shards={s.shard: s for s in shards})

    async def engine_of(_client: Any) -> tuple[str, int]:
        return engine

    monkeypatch.setattr(cutover_store, "record", record)
    monkeypatch.setattr(hold_waits, "waiting_versions", waiting_versions)
    monkeypatch.setattr(content_cutover, "namespaces_of", namespaces_of)
    monkeypatch.setattr(cutover_store, "verified", verified)
    monkeypatch.setattr(cutover_store, "waiting", read)
    monkeypatch.setattr(hold_waits, "free_rows", free_rows)
    monkeypatch.setattr(hold_waits, "run_released", run_released)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(content_directory, "registry", registry)
    monkeypatch.setattr(batch_logs, "engine", engine_of)
    monkeypatch.setattr(settings, "content_writer_port", 7000)
    monkeypatch.setattr(settings, "content_writer_secret", "writer-secret")
    return waiting


async def test_the_check_names_each_wait_the_copy_would_refuse_with_its_holds_and_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the check misses a wait the copy refuses: a speaker erasure's or a label
    reach's with held drafts on an active hold, or a row that names no hold on a document an
    active hold covers; when it names one the copy carries; when it passes a row no active
    hold covers, which the release leg has not finished, or names it as held; or when a line
    lacks the namespace, the scope, the holds that keep the documents or the step that
    clears them."""
    _deployment(
        monkeypatch,
        [
            _wait(1, "speaker", "doc://a"),
            _wait(1, "speaker", "doc://b"),
            _wait(2, "label_reached_drafts", "doc://c", (2,)),
            # Named by no hold, its document covered by a hold placed since.
            _wait(3, "namespace", "doc://d", ()),
            # Its hold released: the release leg has not run it yet.
            _wait(4, "speaker", "doc://e"),
            # Carried to the shard.
            _wait(5, "user_id", "doc://f"),
        ],
        free=(4,),
        holds={"doc://a": (1,), "doc://b": (1,), "doc://c": (2,), "doc://d": (3,)},
    )
    assert await content_cutover_check.refusals() == [
        f"'acme/docs': erasure {_erasure(1)} of scope speaker waits on H-1 for 2 documents, "
        f"and no content shard runs the step of its scope at the release: release H-1 {STEP}",
        f"'acme/docs': erasure {_erasure(2)} of scope label_reached_drafts waits on H-2 for 1 "
        "document, and no content shard runs the step of its scope at the release: release "
        f"H-2 {STEP}",
        f"'acme/docs': erasure {_erasure(3)} of scope namespace waits on H-3 for 1 document, "
        "and its waiting rows name no legal hold, so no shard would carry them: release H-3 "
        f"{STEP}",
        f"'acme/docs': erasure {_erasure(4)} of scope speaker waits for 1 document {PENDING}",
    ]


async def test_the_check_names_nothing_once_the_copy_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the check reads main's waits or names what a content writer lacks after
    the copy ended, which copies nothing more and refuses nothing: the new build's boot
    refuses a missing writer setting itself."""
    _deployment(monkeypatch, [_wait(1, "speaker", "doc://a")], copied=True, shards=())
    monkeypatch.setattr(settings, "content_writer_port", 0)

    async def waiting_versions() -> dict[tuple[str, str], int]:
        raise AssertionError("the waits were read")

    monkeypatch.setattr(hold_waits, "waiting_versions", waiting_versions)
    assert await content_cutover_check.refusals() == []


async def test_the_check_skips_a_namespace_the_copy_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the check names the waits of a namespace the copy verified, which it
    skips."""
    _deployment(monkeypatch, [_wait(1, "speaker", "doc://a")], holds={"doc://a": (1,)})

    async def verified(_org: str) -> set[str]:
        return {NS}

    monkeypatch.setattr(cutover_store, "verified", verified)
    assert await content_cutover_check.refusals() == []


async def test_the_check_reads_the_waits_of_namespaces_that_hold_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the check reads the waits of a namespace that holds no waiting row, one
    round trip a namespace of every org, or of one the copy does not take."""
    _deployment(monkeypatch, [_wait(1, "speaker", "doc://a")], holds={"doc://a": (1,)})
    read: list[tuple[str, str]] = []
    waiting = cutover_store.waiting

    async def spy(org: str, namespace: str) -> list[dict[str, Any]]:
        read.append((org, namespace))
        return await waiting(org, namespace)

    monkeypatch.setattr(cutover_store, "waiting", spy)
    assert len(await content_cutover_check.refusals()) == 1
    assert read == [(ORG, NS)]


@pytest.mark.parametrize(
    ("engine", "shards", "port", "secret", "named"),
    [
        (("SharedMergeTree", 0), (POOLED,), 7000, "s", []),
        (("ReplicatedMergeTree", 2), (POOLED, DEDICATED), 7000, "s", []),
        (("MergeTree", 0), (DEDICATED,), 0, "", ["pooled", "log", "port", "secret"]),
        (("ReplicatedMergeTree", 1), (POOLED,), 7000, "", ["log", "secret"]),
        (("SharedMergeTree", 0), (POOLED,), 0, "s", ["port"]),
    ],
)
async def test_the_check_names_what_content_writes_lack(
    monkeypatch: pytest.MonkeyPatch,
    engine: tuple[str, int],
    shards: tuple[Shard, ...],
    port: int,
    secret: str,
    named: list[str],
) -> None:
    """Fails when the check misses no active pooled shard to place a namespace on, a batch
    log table a content writer does not start on (`batch_logs.check_replicated`), or an
    unset writer port or secret, or names one that is there."""
    _deployment(monkeypatch, shards=shards, engine=engine)
    monkeypatch.setattr(settings, "content_writer_port", port)
    monkeypatch.setattr(settings, "content_writer_secret", secret)
    log = (
        f"{batch_logs.TABLE} is {engine[0]} with {engine[1]} active replica(s): a content "
        "writer needs it on SharedMergeTree or on two or more ClickHouse replicas, so an "
        "acknowledged batch log outlives a server"
    )
    texts = {
        "pooled": content_cutover_check.NO_POOLED,
        "log": log,
        "port": content_cutover_check.NO_PORT,
        "secret": content_cutover_check.NO_SECRET,
    }
    assert await content_cutover_check.refusals() == [texts[n] for n in named]


async def test_a_replaced_pooled_shard_is_no_pooled_shard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the check counts a pooled shard a restore replaced, which takes no
    namespace."""
    replaced = Shard(1, "pooled", "", "pool", "pool_a", content_directory.REPLACED, 1 << 40)
    _deployment(monkeypatch, shards=(replaced, DEDICATED))
    assert await content_cutover_check.refusals() == [content_cutover_check.NO_POOLED]


async def test_holds_that_cannot_be_read_are_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the check stops at a namespace whose holds cannot be read, where the copy
    stops too, instead of naming it and going on."""
    _deployment(monkeypatch, [_wait(1, "speaker", "doc://a")])

    async def free_rows(_org: str, _namespace: str, _limit: int) -> list[dict[str, Any]]:
        raise HoldsUnreadable("the hold record does not parse")

    monkeypatch.setattr(hold_waits, "free_rows", free_rows)
    assert await content_cutover_check.refusals() == [
        "'acme/docs': its legal holds could not be read (the hold record does not parse), and "
        "the copy stops there: run the check again once they read"
    ]


_CASES = [
    *(
        (scope_type, (1,))
        for scope_type in (
            "speaker",
            "speaker_derived",
            "speaker_derived_scrub",
            "speaker_added",
            "speaker_added_below",
            "label_reached_drafts",
        )
    ),
    *(
        (scope_type, ())
        for scope_type in ("user_id", "namespace", "namespace_list", "label_reached")
    ),
    *(
        (scope_type, (1,))
        for scope_type in ("user_id", "namespace", "namespace_list", "label_reached")
    ),
]


@pytest.mark.parametrize("state", ["held", "released", "failed"])
@pytest.mark.parametrize(("scope_type", "holds"), _CASES)
async def test_the_check_and_the_copy_agree_on_each_refusal_case(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, holds: tuple[int, ...], state: str
) -> None:
    """Fails when the check names a wait the copy carries, or misses one it refuses, for
    each case of the copy's refusal tests, with its document held, released, or released
    with its release runner failing. A row no active hold covers is named as one the release
    leg has not finished; the copy runs it, and refuses it, as not finished, only where the
    release leaves a row it would refuse."""
    rows = [_wait(1, "user_id", "doc://kept"), _wait(2, scope_type, "doc://a", holds)]
    _deployment(
        monkeypatch,
        rows,
        free=(1,) if state == "released" else (),
        left=(1,) if state == "failed" else (),
        holds={"doc://kept": (1,), **({"doc://a": (1,)} if state == "held" else {})},
    )
    named = await content_cutover_check.refusals()
    try:
        with shard_replaced_tables.migrating():
            waits = await content_cutover.release_waits(ORG, NS)
            await content_cutover.carried_waits(ORG, NS, waits)
    except content_cutover.CutoverMismatch as e:
        refused = str(e)
    else:
        refused = ""
    rule = content_cutover.refusal(rows[1])
    if state == "held":
        assert bool(named) == bool(refused) == bool(rule)
        return
    pending = f"'acme/docs': erasure {_erasure(2)} of scope {scope_type} waits for 1 document"
    assert named == [f"{pending} {PENDING}"]
    if state == "failed" and rule:
        assert "the cell's release did not finish (RuntimeError), by scope" in refused
    else:
        assert not refused


def _check_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    content_cli._add_content_parser(parser.add_subparsers())
    return parser.parse_args(["content", "cutover", "check"])


def _refusals(monkeypatch: pytest.MonkeyPatch, found: list[str]) -> None:
    async def refusals() -> list[str]:
        return found

    monkeypatch.setattr(content_cutover_check, "refusals", refusals)


def test_the_command_prints_the_refusals_and_exits_1_while_there_are_any(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command exits 0 while it names a refusal, so a script goes on to start
    a build that serves nothing, or exits 1 on a clean deployment."""

    def run_connected(run: Callable[[Any], Coroutine[Any, Any, int]], **kw: Any) -> int:
        assert kw["org_free"].kind == "read"
        return asyncio.run(run(None))

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(content_cli, "run_connected", run_connected)
    _refusals(monkeypatch, [content_cutover_check.NO_PORT])
    args = _check_args()
    assert args.func(args) == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed == {"clean": False, "refusals": [content_cutover_check.NO_PORT]}
    _refusals(monkeypatch, [])
    assert args.func(args) == 0
    assert json.loads(capsys.readouterr().out) == {"clean": True, "refusals": []}


def test_the_command_refuses_outside_the_postgres_authority(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command connects under ClickHouse alone, which has no content
    shards."""

    def run_connected(*_: Any, **__: Any) -> int:
        raise AssertionError("connected")

    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(content_cli, "run_connected", run_connected)
    args = _check_args()
    assert args.func(args) == 2
    assert "only under the Postgres authority" in capsys.readouterr().err


def _doctor_line(monkeypatch: pytest.MonkeyPatch, found: list[str]) -> list[tuple[str, str, str]]:
    """The doctor's `content_cutover` line, its read answering `found`."""

    async def client_read(
        purpose: str, read: Callable[[Any], Awaitable[Any]], *, timeout_s: float
    ) -> Any:
        assert purpose == "loom doctor reads what the content cutover would refuse"
        return await read(None)

    async def close() -> None:
        return None

    _refusals(monkeypatch, found)
    monkeypatch.setattr(doctor, "_doctor_client_read", client_read)
    monkeypatch.setattr(ch, "disconnect_content_shard_clients", close)
    monkeypatch.setattr(pg, "close_pool", close)
    return doctor._content_cutover_checks()


def test_the_doctor_line_warns_of_each_refusal_the_command_prints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `loom doctor` passes a deployment the check names a refusal of, prints
    other sentences than the command, fails on one, which this build serves without, or
    reads anything under ClickHouse alone."""
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    found = [content_cutover_check.NO_POOLED, content_cutover_check.NO_SECRET]
    assert _doctor_line(monkeypatch, found) == [
        ("content_cutover", "WARN", content_cutover_check.NO_POOLED),
        ("content_cutover", "WARN", content_cutover_check.NO_SECRET),
    ]
    assert _doctor_line(monkeypatch, []) == [
        ("content_cutover", "PASS", content_cutover_check.CLEAN)
    ]
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    assert _doctor_line(monkeypatch, found) == []
