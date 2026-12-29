"""`loom code ship` on the indexer instance (server/cli/code_ship.py,
server/code/app/index/paths_ship.py): which shipment it builds for the serving entry,
when it refuses or waits, and how it finishes a batch from its spool.

The indexer's rows are a store in memory, its mirror a real git repository of three
commits, and the serving deployment a fake that keeps the uploaded parts and applies a
batch once every part is stored, when the run waits between two status reads. The spool
records the batch the serving entry applied last as its own, so a delta may follow it."""

from __future__ import annotations

import base64
import contextlib
import gzip
import json
import os
import subprocess
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import _ch, code_ship
from server.cli.code_ship import Answer, Run, Shipped, Spool, Stop
from server.code.app.index import gitrepo
from server.code.app.index.repo_registry import REGISTRY_UNREAD_MESSAGE
from server.code.domain.extract.extractor_stamp import (
    extractor_stamp,
    language_stamps,
    stage_stamps,
)
from server.code.domain.index import path_snapshot as fmt
from server.code.domain.index.state import language_stamp_key, stage_stamp_key
from server.core import leases, pg
from server.core.errors import BackendTimeoutError, BackendUnavailableError
from server.settings import settings
from tests.unit import code_paths_kit as kit

INDEXER = "indexer-org"
SERVING = "serving-org"
# The batch the serving entry applied last, which the spool records as its own.
APPLIED = str(uuid.UUID(int=1))
STAMPS_REFUSAL = (
    "index shipment refused: the index's rows are at other extractor stamps; ship a "
    "complete snapshot"
)


def _git(work: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


def _commit(work: Path, files: dict[str, str | None]) -> str:
    for path, text in files.items():
        target = work / path
        if text is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "change")
    return _git(work, "rev-parse", "HEAD")


class _Indexer:
    """This instance's index in memory: the rows of `kit.STORE_ROWS` at each live path,
    the version each path's rows were last written at, and the entry's state rows,
    settled at `head` unless a test says otherwise."""

    def __init__(self, head: str, paths: set[str]) -> None:
        self.paths = paths
        self.written: dict[str, int] = {}
        self.state: dict[str, dict[str, Any]] = {}
        self.moves: list[str] = []  # the heads a pass publishes, one at each head check
        self.reads = 0  # the shipments read: one state read each
        self.settle(head)

    def settle(self, head: str) -> None:
        values = {"git_head": head, "extractor_stamp": extractor_stamp()}
        values |= {stage_stamp_key(s): v for s, v in stage_stamps().items()}
        values |= {language_stamp_key(f): v for f, v in language_stamps().items()}
        self.state = {k: {"value": v, "detail": ""} for k, v in values.items()}

    def write(self, path: str, *, live: bool) -> None:
        """A pass rewrites `path`'s rows now, or retires it."""
        self.written[path] = time.time_ns()
        if live:
            self.paths.add(path)
        else:
            self.paths.discard(path)

    async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
        assert (org, ns) == (INDEXER, kit.NS)
        self.reads += 1
        return {k: dict(v) for k, v in self.state.items()}

    async def get_state(self, org: str, ns: str, key: str) -> str:
        if key == "git_head" and self.moves:
            self.settle(self.moves.pop(0))
        return str(self.state.get(key, {}).get("value") or "")

    async def paths_written_since(
        self, org: str, ns: str, version: int, model: str, tier: str
    ) -> list[str]:
        assert (model, tier) == (kit.MODEL, "treesitter")
        return sorted(p for p, v in self.written.items() if v > version)

    async def live_paths_page(self, org: str, ns: str, after: str, limit: int) -> list[str]:
        return sorted(p for p in self.paths if p > after)[:limit]

    def _rows(self, kind: str, paths: list[str]) -> dict[str, list[dict[str, Any]]]:
        held = kit.STORE_ROWS[kind]
        rows = held if isinstance(held, list) else [held]
        return {p: [{**r, "path": p} for r in rows] if p in self.paths else [] for p in paths}

    async def live_files_for_paths(self, org: str, ns: str, paths: list[str]) -> Any:
        return self._rows("file", paths)

    async def live_chunks_for_paths(self, org: str, ns: str, paths: list[str], model: str) -> Any:
        assert model == kit.MODEL
        return self._rows("chunks", paths)

    async def live_symbols_for_paths(self, org: str, ns: str, paths: list[str], tier: str) -> Any:
        return self._rows("symbols", paths)

    async def live_edges_for_paths(self, org: str, ns: str, paths: list[str], tier: str) -> Any:
        return self._rows("edges", paths)

    async def live_call_misses_for_paths(self, org: str, ns: str, paths: list[str]) -> Any:
        return self._rows("misses", paths)

    async def live_call_guards_for_paths(self, org: str, ns: str, paths: list[str]) -> Any:
        return self._rows("guards", paths)

    async def live_facets_for_paths(self, org: str, ns: str, paths: list[str]) -> Any:
        return self._rows("facets", paths)

    async def live_contracts_for_paths(self, org: str, ns: str, paths: list[str]) -> Any:
        return self._rows("contracts", paths)


def _not_found() -> Answer:
    return Answer(404, {"detail": {"code": "RESOURCE_NOT_FOUND", "message": "not found"}})


class _Serving:
    """The serving deployment: its entry's status, the batches uploaded to it, and an
    apply that runs while the run waits. A delta applies on the entry's head unless
    `refuse_deltas`; a complete snapshot at any head."""

    def __init__(self, entry: dict[str, Any]) -> None:
        self.entry = entry
        self.batches: dict[str, dict[str, Any]] = {}
        self.sent: list[int] = []
        self.refuse_deltas = False
        self.down_at: set[int] = set()  # part numbers whose uploads get no answer
        self.part0: Answer | None = None  # what an upload of part 0 is answered

    async def whoami(self) -> Answer:
        return Answer(200, {"authenticated": True, "org": SERVING})

    async def call(self, op: str, body: dict[str, Any], *, timeout_s: float) -> Answer:
        assert (body["org"], body["namespace"]) == (SERVING, kit.NS)
        if op == "code.paths_status":
            return self._status(body["batch_id"])
        assert op == "code.paths_ingest"
        return self._ingest(body)

    def _shown(self, batch_id: str) -> dict[str, Any]:
        batch = self.batches[batch_id]
        total = batch["header"]["total_parts"]
        return {
            "batch_id": batch_id,
            "status": batch["status"],
            "parts_received": len(batch["parts"]),
            "total_parts": total,
            "missing_parts": [s for s in range(total) if s not in batch["parts"]],
            "paths": batch["header"]["paths"],
            "paths_applied": batch["header"]["paths"] if batch["status"] == "applied" else 0,
            "error": batch["error"],
            "commit_sha": batch["header"]["commit_sha"],
        }

    def _status(self, batch_id: str) -> Answer:
        if batch_id:
            return Answer(200, self._shown(batch_id)) if batch_id in self.batches else _not_found()
        newest = self._shown(list(self.batches)[-1]) if self.batches else {}
        return Answer(200, {**self.entry, **newest})

    def _ingest(self, body: dict[str, Any]) -> Answer:
        seq = int(body["seq"])
        if seq in self.down_at:
            return Answer(0, {"detail": "ConnectionResetError"})
        if seq == 0 and self.part0 is not None:
            return self.part0
        batch = self.batches.get(body["batch_id"])
        if batch is None:
            assert seq == 0, "part 0 starts a batch"
            header = fmt.PathsHeader.model_validate(body["header"]).model_dump(mode="json")
            batch = {"header": header, "parts": {}, "status": "pending", "error": ""}
            self.batches[body["batch_id"]] = batch
        batch["parts"][seq] = body["payload"]
        self.sent.append(seq)
        return Answer(200, {"batch_id": body["batch_id"], "parts_received": len(batch["parts"])})

    async def apply(self, _seconds: float) -> None:
        for batch_id, batch in self.batches.items():
            header = batch["header"]
            if batch["status"] != "pending" or len(batch["parts"]) < header["total_parts"]:
                continue
            if not header["complete"] and self.refuse_deltas:
                batch.update(status="failed", error=STAMPS_REFUSAL)
                continue
            batch["status"] = "applied"
            self.entry.update(git_head=header["commit_sha"], index_shipment=batch_id)

    def body(self, batch_id: str) -> list[dict[str, Any]]:
        """The batch's records and live-path lines, decoded."""
        parts = self.batches[batch_id]["parts"]
        data = b"".join(gzip.decompress(base64.b64decode(parts[s])) for s in sorted(parts))
        return [json.loads(line) for line in data.splitlines()]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A repository whose main line is `first`, `second`, the merge of a side branch's
    commit and `third`; this instance's entry of it at `third`, settled, with `src/a.py`,
    `src/b.py` and `src/side.py` live, and a serving entry of the same shape at `second`,
    whose last applied batch the spool records."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    first = _commit(work, {"src/a.py": "a\n", "src/c.py": "c\n", "docs/x.md": "x\n"})
    _git(work, "checkout", "-q", "-b", "side")
    side = _commit(work, {"src/side.py": "side\n"})
    _git(work, "checkout", "-q", "main")
    second = _commit(work, {"src/b.py": "b\n"})
    _git(work, "merge", "-q", "--no-ff", "side", "-m", "merge side")
    merged = _git(work, "rev-parse", "HEAD")
    third = _commit(work, {"src/b.py": "b2\n", "src/c.py": None, "docs/x.md": "y\n"})
    cfg = kit.entry(
        org=INDEXER, indexer="local", git_dir=str(work / ".git"), path_prefixes=("src/",)
    )
    indexer = _Indexer(third, {"src/a.py", "src/b.py", "src/side.py"})
    serving = _Serving(
        {
            "format_version": fmt.FORMAT_VERSION,
            "shape": fmt.shape_of(cfg),
            "git_head": second,
            "index_shipment": APPLIED,
            "extractor_stamp": extractor_stamp(),
            "stage_stamps": stage_stamps(),
            "language_stamps": language_stamps(),
            "settings": fmt.row_settings(),
        }
    )

    @contextlib.asynccontextmanager
    async def lease(name: str, *, ttl_s: float, **_: Any) -> AsyncIterator[None]:
        assert name.startswith("code_refresh:")
        yield None

    monkeypatch.setattr(leases, "cluster_lease", lease)
    spool = Spool.of(tmp_path / "spool", cfg, "https://serving.example", SERVING)
    spool.root.mkdir(parents=True)
    spool.record(Shipped(APPLIED, 0))
    run = Run(
        cfg=cfg,
        git_dir=str(work / ".git"),
        repo=indexer,
        serving=serving,
        org=SERVING,
        spool=spool,
        model=kit.MODEL,
        part_chars=fmt.MIN_PART_CHARS,
        read_slack_s=0,
        sleep=serving.apply,
    )
    return SimpleNamespace(
        run=run,
        indexer=indexer,
        serving=serving,
        commits=SimpleNamespace(first=first, side=side, second=second, merged=merged, third=third),
        work=work,
    )


def _events(out: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in out.splitlines()]


def _cut(out: str) -> dict[str, Any]:
    (cut,) = [e for e in _events(out) if e["event"] == "cut"]
    return cut


def _live_paths(body: list[dict[str, Any]]) -> list[str]:
    return [p for line in body if "live_paths" in line for p in line["live_paths"]]


async def test_a_delta_ships_what_git_changed_in_the_entrys_scope(
    world: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """From the serving head to this instance's: the changed file and the deleted one,
    not the file outside the entry's prefixes."""
    assert await code_ship.ship(world.run) == code_ship.SENT
    cut = _cut(capsys.readouterr().out)
    assert (cut["complete"], cut["base_sha"], cut["commit_sha"]) == (
        False,
        world.commits.second,
        world.commits.third,
    )
    body = world.serving.body(cut["batch_id"])
    assert [(r["path"], r.get("deleted", False)) for r in body] == [
        ("src/b.py", False),
        ("src/c.py", True),
        ("src/side.py", False),
    ]
    header = world.serving.batches[cut["batch_id"]]["header"]
    assert header["chain"][0] == [world.commits.third, header["chain"][0][1]]
    assert header["shape"] == fmt.shape_of(world.run.cfg)
    assert world.serving.entry["git_head"] == world.commits.third
    assert not list((world.run.spool.root).glob("part-*"))


@pytest.mark.parametrize(
    "reason",
    [
        "no serving head",
        "off the first-parent line",
        "unknown head",
        "other stamps",
        "other settings",
        "newest failed",
        "no batch recorded",
        "another batch applied",
        "asked",
    ],
)
async def test_each_reason_for_a_complete_snapshot_gives_one(
    world: Any, capsys: pytest.CaptureFixture[str], reason: str
) -> None:
    entry = world.serving.entry
    if reason == "no batch recorded":
        world.run.spool = Spool(world.run.spool.root.parent / "new")
    elif reason == "another batch applied":  # another sender's, at the same serving head
        entry["index_shipment"] = str(uuid.UUID(int=2))
    elif reason == "no serving head":
        entry["git_head"] = ""
    elif reason == "off the first-parent line":
        entry["git_head"] = world.commits.side
    elif reason == "unknown head":
        entry["git_head"] = "e" * 40
    elif reason == "other stamps":
        entry["stage_stamps"] = {**stage_stamps(), "chunk": "0" * 16}
    elif reason == "other settings":
        entry["settings"] = {**fmt.row_settings(), "code_chunk_max_chars": "1"}
    elif reason == "newest failed":
        world.serving.batches["0" * 32] = {
            "header": {"total_parts": 1, "paths": 0, "commit_sha": world.commits.second},
            "parts": {0: ""},
            "status": "failed",
            "error": STAMPS_REFUSAL,
        }
    else:
        world.run.forced = True
    assert await code_ship.ship(world.run) == code_ship.SENT
    cut = _cut(capsys.readouterr().out)
    assert (cut["complete"], cut["base_sha"], cut["paths"]) == (True, "", 3)
    body = world.serving.body(cut["batch_id"])
    live = ["src/a.py", "src/b.py", "src/side.py"]
    assert [r["path"] for r in body if "path" in r] == live
    assert _live_paths(body) == live
    # the records are the rows this instance holds, doc lines and contract facets included,
    # read from the line as the serving deployment reads it
    record, problem = fmt.parse_line(json.dumps(body[0]).encode())
    assert problem == "" and isinstance(record, fmt.PathSnapshot)
    assert record.chunks[0].doc_lines == [1] and record.contracts


async def test_equal_heads_send_nothing_and_a_paths_file_sends_its_paths(
    world: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    world.serving.entry["git_head"] = world.commits.third
    assert await code_ship.ship(world.run) == code_ship.SENT
    assert [e["event"] for e in _events(capsys.readouterr().out)] == ["current"]
    assert world.serving.batches == {}

    # a listed path outside the entry's scope is no shipment
    world.run.listed = ("docs/x.md",)
    assert await code_ship.ship(world.run) == code_ship.SENT
    assert [e["event"] for e in _events(capsys.readouterr().out)] == ["current"]
    assert world.serving.batches == {}

    world.run.listed = ("src/a.py", "docs/x.md")
    assert await code_ship.ship(world.run) == code_ship.SENT
    cut = _cut(capsys.readouterr().out)
    assert (cut["complete"], cut["base_sha"], cut["commit_sha"]) == (
        False,
        world.commits.third,
        world.commits.third,
    )
    assert [r["path"] for r in world.serving.body(cut["batch_id"])] == ["src/a.py"]


async def test_a_shape_or_format_that_differs_is_refused_before_a_part_is_cut(
    world: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    shape = dict(world.serving.entry["shape"])
    shape["embed_exclude"] = '["tests/**"]'
    shape["namespace"] = '"code-other"'
    world.serving.entry.update(shape=shape, format_version=1)
    assert await code_ship.ship(world.run) == code_ship.REFUSED
    err = capsys.readouterr().err
    assert (
        f"format_version: this instance writes {fmt.FORMAT_VERSION} "
        "and the serving deployment reads 1"
    ) in err
    assert (
        "shape.embed_exclude: this instance's entry has [] (embed_exclude, else "
        'LOOM_CODE_EMBED_EXCLUDE), the serving entry has ["tests/**"] '
        "(code.repo.add embed_exclude)"
    ) in err
    assert "(code.repo.add index_namespace)" in err
    assert world.serving.batches == {}
    assert not list(world.run.spool.root.rglob("part-*"))


@pytest.mark.parametrize("why", ["lease held", "heal recorded", "other stamps here", "no head"])
async def test_an_entry_that_is_not_settled_here_waits(
    world: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], why: str
) -> None:
    state = world.indexer.state
    if why == "lease held":

        @contextlib.asynccontextmanager
        async def held(name: str, *, ttl_s: float, **_: Any) -> AsyncIterator[None]:
            raise leases.LeaseBusy(name)
            yield None

        monkeypatch.setattr(leases, "cluster_lease", held)
    elif why == "heal recorded":
        state["extractor_stamp"]["detail"] = json.dumps({"target": extractor_stamp()})
    elif why == "other stamps here":
        state["extractor_stamp_lang_python"]["value"] = "0" * 16
    else:
        del state["git_head"]
    assert await code_ship.ship(world.run) == code_ship.RETRY
    assert world.serving.batches == {}
    assert "loom code ship:" in capsys.readouterr().err


async def test_the_read_waits_for_the_refresh_lease_as_long_as_an_ingest_pass_may_hold_it(
    world: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The ingest pass holds an entry's refresh lease until its last leg: the read waits for
    it, says so with the holder, and names the holder when the lease stays held. The run
    holds the lease as `loom code ship`, so a writer that waits on it can say so."""
    from server.code.app.ingest import refresh_lease_name
    from server.workers.registry import pass_deadline_seconds

    waits: list[float] = []
    holders: list[str] = []
    stays_held = False

    @contextlib.asynccontextmanager
    async def lease(
        name: str, *, ttl_s: float, wait_s: float, holder: str, on_wait: Any
    ) -> AsyncIterator[None]:
        waits.append(wait_s)
        holders.append(holder)
        on_wait("the code_ingest pass on workers-1")
        if stays_held:
            raise leases.LeaseBusy(name, "the code_ingest pass on workers-1")
        yield None

    monkeypatch.setattr(leases, "cluster_lease", lease)
    world.serving.entry["git_head"] = world.commits.third
    assert await code_ship.ship(world.run) == code_ship.SENT
    events = _events(capsys.readouterr().out)
    assert events[0] == {
        "event": "waiting",
        "lease": refresh_lease_name(world.run.cfg.org, world.run.cfg.namespace),
        "holder": "the code_ingest pass on workers-1",
    }
    assert waits == [pass_deadline_seconds("code_ingest")]
    assert [h.partition(" on ")[0] for h in holders] == ["loom code ship"]
    stays_held = True
    assert await code_ship.ship(world.run) == code_ship.RETRY
    err = capsys.readouterr().err
    assert "stayed held by the code_ingest pass on workers-1" in err


async def test_a_head_that_moves_while_it_is_read_is_read_again_once(
    world: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    c, indexer = world.commits, world.indexer
    # the pass publishes `third` while the rows at `merged` are read: they are read again
    indexer.settle(c.merged)
    indexer.moves = [c.third]
    assert await code_ship.ship(world.run) == code_ship.SENT
    cut = _cut(capsys.readouterr().out)
    assert (cut["commit_sha"], cut["paths"], indexer.reads) == (c.third, 3, 2)
    assert world.serving.entry["git_head"] == c.third

    # moved again after the second read: nothing is cut
    world.run.forced = True
    indexer.moves = [c.merged, c.third]
    assert await code_ship.ship(world.run) == code_ship.RETRY
    assert "moved twice" in capsys.readouterr().err
    assert indexer.reads == 4 and len(world.serving.batches) == 1


async def test_a_resumed_batch_uploads_only_its_missing_parts(
    world: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    world.serving.down_at = {2}
    world.run.sleep = _no_wait
    assert await code_ship.ship(world.run) == code_ship.RETRY
    cut = _cut(capsys.readouterr().out)
    assert cut["parts"] > 3 and world.serving.sent == [0, 1]
    assert world.run.spool.pending() is not None

    world.serving.sent.clear()
    world.serving.down_at.clear()
    world.run.sleep = world.serving.apply
    assert await code_ship.ship(world.run) == code_ship.SENT
    events = _events(capsys.readouterr().out)
    assert events[0] == {"event": "resumed", "batch_id": cut["batch_id"], "complete": False}
    assert world.serving.sent == list(range(2, cut["parts"]))
    assert world.serving.batches[cut["batch_id"]]["status"] == "applied"
    assert world.run.spool.pending() is None
    # the serving entry is at this head now: nothing more is cut
    assert [e["event"] for e in events if e["event"] in ("cut", "current")] == ["current"]


async def _no_wait(_seconds: float) -> None:
    """A retry's wait, with no apply in it: a send that gets no answer is sent
    `SENDS` times."""


async def test_a_failed_delta_is_followed_by_one_complete_snapshot(
    world: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    world.serving.refuse_deltas = True
    assert await code_ship.ship(world.run) == code_ship.SENT
    events = _events(capsys.readouterr().out)
    cuts = [e for e in events if e["event"] == "cut"]
    assert [c["complete"] for c in cuts] == [False, True]
    states = [(e["batch_id"], e["status"]) for e in events if e["event"] == "batch"]
    assert (cuts[0]["batch_id"], "failed") in states
    assert (cuts[1]["batch_id"], "applied") in states


@pytest.mark.parametrize(
    ("status", "code", "exit"),
    [
        (422, "INDEXER_MISMATCH", code_ship.REFUSED),
        (422, "BATCH_CONFLICT", code_ship.RETRY),
        (422, "BATCH_NOT_STARTED", code_ship.RETRY),
        (404, "RESOURCE_NOT_FOUND", code_ship.RETRY),
    ],
)
async def test_a_batch_that_cannot_be_finished_is_dropped(
    world: Any, capsys: pytest.CaptureFixture[str], status: int, code: str, exit: int
) -> None:
    """A mismatch refuses the run; a batch that is gone or takes no more parts, as after
    an erasure cancelled it, is for the next run to cut anew."""
    world.serving.part0 = Answer(status, {"detail": {"code": code, "message": "not taken"}})
    assert await code_ship.ship(world.run) == exit
    assert f"HTTP {status} {code}: not taken" in capsys.readouterr().err
    assert world.run.spool.pending() is None


@pytest.mark.parametrize(
    "busy",
    [
        Answer(503, {"detail": {"code": "OVERLOADED", "retryable": True, "retry_after_s": 60}}),
        Answer(
            409, {"detail": {"code": "ERASURE_RUNNING", "retryable": True, "retry_after_s": 60}}
        ),
    ],
)
async def test_a_busy_deployment_is_asked_again_after_the_wait_it_names(
    world: Any, busy: Answer
) -> None:
    waits: list[float] = []
    answers = [busy] * 2
    serving = world.serving
    call = serving.call

    async def answered(op: str, body: dict[str, Any], *, timeout_s: float) -> Answer:
        if op == "code.paths_ingest" and answers:
            return answers.pop()
        return await call(op, body, timeout_s=timeout_s)

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        await serving.apply(seconds)

    serving.call, world.run.sleep = answered, sleep
    assert await code_ship.ship(world.run) == code_ship.SENT
    assert waits[:2] == [60.0, 60.0]


async def test_an_error_the_deployment_marks_not_retryable_is_refused_at_once(
    world: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    quota = {"code": "QUOTA_EXCEEDED", "message": "full", "retryable": False}
    world.serving.part0 = Answer(409, {"detail": quota})
    assert await code_ship.ship(world.run) == code_ship.REFUSED
    assert "HTTP 409 QUOTA_EXCEEDED: full" in capsys.readouterr().err
    assert world.serving.batches == {}


async def test_a_token_the_deployment_refuses_is_a_refusal(world: Any) -> None:
    async def refused() -> Answer:
        return Answer(200, {"authenticated": False, "reason": "token expired"})

    world.serving.whoami = refused
    with pytest.raises(Stop) as stop:
        await code_ship.serving_org(world.serving)
    assert stop.value.code == code_ship.REFUSED
    assert "does not take LOOM_SHIP_TOKEN: token expired" in stop.value.message
    assert await code_ship.serving_org(_Serving({})) == SERVING


async def test_a_delta_sends_the_paths_rewritten_since_the_last_applied_batch(
    world: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """At the same head, a pass re-extracts a dependent and retires a path the rules now
    refuse: no commit names either, and the next delta sends both."""
    assert await code_ship.ship(world.run) == code_ship.SENT
    capsys.readouterr()
    world.indexer.write("src/a.py", live=True)
    world.indexer.write("src/side.py", live=False)
    assert await code_ship.ship(world.run) == code_ship.SENT
    cut = _cut(capsys.readouterr().out)
    third = world.commits.third
    assert (cut["base_sha"], cut["commit_sha"]) == (third, third)
    body = world.serving.body(cut["batch_id"])
    assert [(r["path"], r.get("deleted", False)) for r in body] == [
        ("src/a.py", False),
        ("src/side.py", True),
    ]
    # nothing written since that batch was read
    assert await code_ship.ship(world.run) == code_ship.SENT
    assert [e["event"] for e in _events(capsys.readouterr().out)] == ["current"]


async def test_under_clickhouse_alone_a_path_written_before_a_read_is_sent_again(
    world: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A row's version is taken when a pass builds it, and under ClickHouse alone a pass of
    an earlier build, which takes no lease, may insert it after a read, up to two ingest
    pass caps after the build: what was written that long before a read may not have been
    read, so the next delta sends it again."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    world.serving.entry["git_head"] = world.commits.third
    world.indexer.written["src/a.py"] = time.time_ns() - 400 * 10**9
    world.run.read_slack_s = code_ship.default_read_slack_s()
    assert world.run.read_slack_s == 2 * settings.code_ingest_max_pass_seconds
    for _ in range(2):
        assert await code_ship.ship(world.run) == code_ship.SENT
        assert _cut(capsys.readouterr().out)["paths"] == 1
    world.run.read_slack_s = 0
    assert await code_ship.ship(world.run) == code_ship.SENT
    assert _cut(capsys.readouterr().out)["paths"] == 1
    assert await code_ship.ship(world.run) == code_ship.SENT
    assert [e["event"] for e in _events(capsys.readouterr().out)] == ["current"]


@pytest.mark.parametrize(("seconds", "accepted"), [(0, False), (59, False), (60, True)])
def test_the_ingest_pass_deadline_that_sizes_the_read_slack_is_at_least_a_minute(
    seconds: int, accepted: bool
) -> None:
    """At 0 the supervisor would cap the pass at its own default while the read slack under
    ClickHouse alone, two of these deadlines, would be 0. Fails while the field takes any
    value."""
    from pydantic import ValidationError

    from server.settings.catalog import CodeSettings

    if accepted:
        loaded = CodeSettings(code_ingest_max_pass_seconds=seconds)
        assert loaded.code_ingest_max_pass_seconds == seconds
    else:
        with pytest.raises(ValidationError, match="code_ingest_max_pass_seconds"):
            CodeSettings(code_ingest_max_pass_seconds=seconds)


async def test_in_postgres_mode_a_path_is_sent_again_only_within_the_clock_slack(
    world: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The read takes the refresh lease every pass of this build holds from a row's build
    to its insert, and in Postgres mode a pass of an earlier build does too, so a path
    written before the clock slack is sent once."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    world.serving.entry["git_head"] = world.commits.third
    world.indexer.written["src/a.py"] = time.time_ns() - 400 * 10**9
    world.run.read_slack_s = code_ship.default_read_slack_s()
    assert world.run.read_slack_s < 400
    assert await code_ship.ship(world.run) == code_ship.SENT
    assert _cut(capsys.readouterr().out)["paths"] == 1
    assert await code_ship.ship(world.run) == code_ship.SENT
    assert [e["event"] for e in _events(capsys.readouterr().out)] == ["current"]


async def test_a_failure_of_this_instances_store_git_or_spool_has_its_exit_code(
    world: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def unavailable(org: str, ns: str) -> Any:
        raise BackendUnavailableError("ClickHouse is unavailable")

    async def git_fails(*_a: Any) -> Any:
        raise gitrepo.GitError("git rev-list failed")

    async def past_deadline(*_a: Any) -> Any:
        raise BackendTimeoutError("read past its deadline", statement_class="read", timeout_s=30)

    indexer = world.indexer
    with monkeypatch.context() as m:
        m.setattr(indexer, "all_state", unavailable)
        assert await code_ship.ship(world.run) == code_ship.RETRY
    assert "BackendUnavailableError: ClickHouse is unavailable" in capsys.readouterr().err
    with monkeypatch.context() as m:
        m.setattr(indexer, "paths_written_since", past_deadline)
        assert await code_ship.ship(world.run) == code_ship.RETRY
    assert "BackendTimeoutError: read past its deadline" in capsys.readouterr().err
    with monkeypatch.context() as m:
        m.setattr(gitrepo, "first_parent_ancestor", git_fails)
        assert await code_ship.ship(world.run) == code_ship.RETRY
    assert "GitError: git rev-list failed" in capsys.readouterr().err
    # a spool that cannot be written is refused, and not taken for one in use
    world.run.spool = Spool(world.run.spool.root.parent / "unwritable")
    world.run.spool.root.mkdir()
    (world.run.spool.root / "lock").mkdir()
    assert await code_ship.ship(world.run) == code_ship.REFUSED
    err = capsys.readouterr().err
    assert "IsADirectoryError" in err and "another run" not in err


@pytest.mark.parametrize(
    ("configured", "why", "exit"),
    [
        ("unread", REGISTRY_UNREAD_MESSAGE, code_ship.RETRY),
        ("none", "no code namespace addressed", code_ship.REFUSED),
        (
            "another",
            "o/code-o is not a configured code repo entry: pass --namespace code-a, or "
            "configure o/code-o",
            code_ship.REFUSED,
        ),
    ],
)
async def test_an_unread_registry_exits_75_and_an_entry_not_shipped_from_here_2(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    configured: str,
    why: str,
    exit: int,
) -> None:
    """A ship with no `--namespace` resolves the default one's entry before it connects:
    an unread registry is retried, and no namespace or a default namespace no entry
    holds is refused. Fails when the command declares its org first, or ships another
    entry of the org under the default name."""
    from server.code.domain.index import repos

    connected: list[Any] = []

    async def connect(ch: Any, args: Any) -> None:
        connected.append(args)

    addressed = "" if configured == "none" else "o"
    monkeypatch.setattr(settings, "code_org", addressed)
    monkeypatch.setattr(settings, "code_namespace", "code-o" if addressed else "")
    entries = [{"namespace": "code-a", "repo": "acme/a"}] if configured == "another" else []
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    monkeypatch.setattr(repos, "_config_errors", {})
    monkeypatch.setattr(repos, "_config_errors_logged", set())
    monkeypatch.setattr(repos, "_registry_loaded", configured != "unread")
    monkeypatch.setenv(code_ship.SHIP_TOKEN_ENV, "token")
    monkeypatch.setattr(_ch, "connect_code_plane", connect)
    args = SimpleNamespace(to="https://serving.example", paths_file="", org=None, namespace=None)
    assert await code_ship._ship_command(args) == exit
    assert f"loom code ship: {why}" in capsys.readouterr().err
    assert connected == []


async def test_a_ship_whose_connect_refuses_its_org_exits_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an exit `connect_code_plane` raises for a resolved entry, as a cell does
    for an org it does not hold, leaves `loom code ship` with another code than its
    refusal's."""

    async def connect(ch: Any, args: Any) -> None:
        raise SystemExit("refusing: this cell does not hold org o")

    monkeypatch.setenv(code_ship.SHIP_TOKEN_ENV, "token")
    monkeypatch.setattr(code_ship, "_repo_cfg", lambda args: SimpleNamespace(label="o/repo"))
    monkeypatch.setattr(code_ship, "_local_entry", lambda entry: entry)
    monkeypatch.setattr(_ch, "connect_code_plane", connect)
    args = SimpleNamespace(to="https://serving.example", paths_file="")
    assert await code_ship._ship_command(args) == code_ship.REFUSED
    assert "loom code ship: refusing: this cell does not hold org o" in capsys.readouterr().err


def _denied() -> Exception:
    e = Exception("permission denied for table cell_first")
    e.sqlstate = "42501"  # type: ignore[attr-defined]
    return e


async def _ship_reading_cell_state(monkeypatch: pytest.MonkeyPatch, read: Any) -> int:
    """A ship under the Postgres authority with LOOM_CELL unset whose cell state read, made
    as it connects, answers `read`, or raises it."""

    async def state() -> tuple[str, str]:
        if isinstance(read, BaseException):
            raise read
        return read

    async def connect(ch: Any, args: Any) -> None:
        await _ch.check_unset_cell()

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(_ch, "_read_state", state)
    monkeypatch.setenv(code_ship.SHIP_TOKEN_ENV, "token")
    monkeypatch.setattr(code_ship, "_repo_cfg", lambda args: SimpleNamespace(label="o/repo"))
    monkeypatch.setattr(code_ship, "_local_entry", lambda entry: entry)
    monkeypatch.setattr(_ch, "connect_code_plane", connect)
    return await code_ship._ship_command(
        SimpleNamespace(to="https://serving.example", paths_file="")
    )


@pytest.mark.parametrize(
    "read",
    [TimeoutError(), pg.PostgresUnavailableError("Postgres is unavailable")],
    ids=["timeout", "unavailable"],
)
async def test_a_ship_whose_postgres_does_not_answer_at_its_start_exits_75(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], read: Exception
) -> None:
    """The cell state read is retried when Postgres does not answer, as a Postgres failure
    later in the run is, and the line says so without refusing. Fails while every failed
    read exits 2."""
    assert await _ship_reading_cell_state(monkeypatch, read) == code_ship.RETRY
    err = capsys.readouterr().err
    assert "loom code ship: this deployment's cell state could not be read" in err
    assert "try again" in err and "refusing" not in err


@pytest.mark.parametrize(
    "read",
    [_denied(), ("partial", ""), ("enforced", "eu-1")],
    ids=["denied", "partial", "enforced"],
)
async def test_a_ship_whose_cell_state_refuses_it_exits_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], read: Any
) -> None:
    """A missing grant, or a cell state that refuses the command, is refused."""
    assert await _ship_reading_cell_state(monkeypatch, read) == code_ship.REFUSED
    assert "loom code ship: refusing: this deployment" in capsys.readouterr().err


async def test_a_ship_takes_the_served_models_label_without_building_its_embedder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`loom code ship` sends the rows stored under the served model's label and embeds
    nothing, so it runs where building that embedder refuses for a missing key. Fails
    while the run's model comes from `get_embedder()`."""
    from server.code.app.index import mirrors
    from server.embedding import embedder

    def refused() -> Any:
        raise embedder.EmbedderKeyMissing("text-embedding-3-large", "openai", "no key")

    async def connect(ch: Any, args: Any) -> None:
        return None

    async def on_disk(cfg: Any) -> str:
        return str(tmp_path)

    async def serving_org(serving: Any) -> str:
        return "acme"

    shipped: list[Run] = []

    async def ship(run: Run) -> int:
        shipped.append(run)
        return 0

    cfg = SimpleNamespace(label="acme/repo")
    monkeypatch.setenv(code_ship.SHIP_TOKEN_ENV, "token")
    monkeypatch.setattr(settings, "embedding_model", "text-embedding-3-large")
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setattr(embedder, "get_embedder", refused)
    monkeypatch.setattr(_ch, "connect_code_plane", connect)
    monkeypatch.setattr(code_ship, "_repo_cfg", lambda args: cfg)
    monkeypatch.setattr(code_ship, "_local_entry", lambda entry: entry)
    monkeypatch.setattr(mirrors, "dir_on_disk", on_disk)
    monkeypatch.setattr(code_ship, "serving_org", serving_org)
    monkeypatch.setattr(Spool, "of", lambda *_: None)
    monkeypatch.setattr(code_ship, "_ship", ship)
    args = SimpleNamespace(
        to="https://serving.example", paths_file="", spool=str(tmp_path), complete=False
    )
    assert await code_ship._ship_command(args) == 0
    assert [run.model for run in shipped] == ["text-embedding-3-large"]


@pytest.mark.parametrize(
    ("answer", "retryable"),
    [
        # the deployment's own class wins over the status
        (Answer(409, {"detail": {"code": "IDEMPOTENT_IN_PROGRESS", "retryable": True}}), True),
        (Answer(503, {"detail": {"code": "TENANCY_REFUSED", "retryable": False}}), False),
        # no Loom error: no answer, or a proxy's status
        (Answer(0, {"detail": "ConnectionResetError"}), True),
        (Answer(502, {"detail": "Bad Gateway"}), True),
        (Answer(504, {"detail": "Gateway Timeout"}), True),
        (Answer(500, {"detail": "Internal Server Error"}), False),
        (Answer(429, {}), True),
    ],
)
def test_an_answer_is_sent_again_as_the_error_catalogue_classes_it(
    answer: Answer, retryable: bool
) -> None:
    assert answer.retryable is retryable


async def test_a_spool_another_run_holds_waits(
    world: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    fd = world.run.spool.lock()
    assert fd is not None
    try:
        assert await code_ship.ship(world.run) == code_ship.RETRY
    finally:
        os.close(fd)
    assert "another run ships this entry" in capsys.readouterr().err
    assert world.serving.batches == {}


@pytest.mark.parametrize("line", ["./src/a.py", "src//a.py", "/etc/passwd", "src/../x.py"])
def test_a_paths_file_line_that_is_no_repository_path_refuses_the_run(
    tmp_path: Path, line: str
) -> None:
    listed = tmp_path / "paths.txt"
    listed.write_text(f"src/a.py\n\n{line}\n")
    with pytest.raises(Stop) as stop:
        code_ship._listed(str(listed))
    assert stop.value.code == code_ship.REFUSED and "--paths-file" in stop.value.message
    listed.write_text("src/a.py\n src/b.py \nsrc/a.py\n")
    assert code_ship._listed(str(listed)) == ("src/a.py", "src/b.py")


async def test_the_first_parent_check_reads_the_main_line(world: Any) -> None:
    git_dir, c = world.run.git_dir, world.commits
    for ancestor in (c.first, c.second, c.merged, c.third):
        assert await gitrepo.first_parent_ancestor(git_dir, ancestor, c.third)
    # an ancestor through the merge's second parent, a descendant, a commit git lacks
    for other in (c.side, "e" * 40):
        assert not await gitrepo.first_parent_ancestor(git_dir, other, c.third)
    assert not await gitrepo.first_parent_ancestor(git_dir, c.third, c.second)
