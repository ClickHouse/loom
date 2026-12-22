"""`loom code ship` on the indexer instance (server/cli/code_ship.py,
server/code/app/index/paths_ship.py): which shipment it builds for the serving entry,
when it refuses or waits, and how it finishes a batch from its spool.

The indexer's rows are a store in memory, its mirror a real git repository of three
commits, and the serving deployment a fake that keeps the uploaded parts and applies a
batch once every part is stored, when the run waits between two status reads."""

from __future__ import annotations

import base64
import contextlib
import gzip
import json
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import code_ship
from server.cli.code_ship import Answer, Run
from server.code.app.index import gitrepo
from server.code.domain.extract.extractor_stamp import (
    extractor_stamp,
    language_stamps,
    stage_stamps,
)
from server.code.domain.index import path_snapshot as fmt
from server.core import leases
from tests.unit import code_paths_kit as kit

INDEXER = "indexer-org"
SERVING = "serving-org"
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
    and the entry's state rows, settled at `head` unless a test says otherwise."""

    def __init__(self, head: str, paths: set[str]) -> None:
        self.paths = paths
        self.state: dict[str, dict[str, Any]] = {}
        self.heads: list[str] = []  # the heads later `git_head` reads answer, in turn
        self.settle(head)

    def settle(self, head: str) -> None:
        values = {"git_head": head, "extractor_stamp": extractor_stamp()}
        values |= {f"extractor_stamp_{s}": v for s, v in stage_stamps().items()}
        values |= {f"extractor_stamp_lang_{f}": v for f, v in language_stamps().items()}
        self.state = {k: {"value": v, "detail": ""} for k, v in values.items()}

    async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
        assert (org, ns) == (INDEXER, kit.NS)
        return {k: dict(v) for k, v in self.state.items()}

    async def get_state(self, org: str, ns: str, key: str) -> str:
        if key == "git_head" and self.heads:
            return self.heads.pop(0)
        return str(self.state.get(key, {}).get("value") or "")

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
        for batch in self.batches.values():
            header = batch["header"]
            if batch["status"] != "pending" or len(batch["parts"]) < header["total_parts"]:
                continue
            if not header["complete"] and self.refuse_deltas:
                batch.update(status="failed", error=STAMPS_REFUSAL)
                continue
            batch["status"] = "applied"
            self.entry["git_head"] = header["commit_sha"]

    def body(self, batch_id: str) -> list[dict[str, Any]]:
        """The batch's records and live-path lines, decoded."""
        parts = self.batches[batch_id]["parts"]
        data = b"".join(gzip.decompress(base64.b64decode(parts[s])) for s in sorted(parts))
        return [json.loads(line) for line in data.splitlines()]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A repository whose main line is `first`, `second`, the merge of a side branch's
    commit and `third`; this instance's entry of it at `third`, settled, with `src/a.py`,
    `src/b.py` and `src/side.py` live, and a serving entry of the same shape at `second`."""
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
            "extractor_stamp": extractor_stamp(),
            "stage_stamps": stage_stamps(),
            "language_stamps": language_stamps(),
            "settings": fmt.row_settings(),
        }
    )

    @contextlib.asynccontextmanager
    async def lease(name: str, *, ttl_s: float) -> AsyncIterator[None]:
        assert name.startswith("code_refresh:")
        yield None

    monkeypatch.setattr(leases, "cluster_lease", lease)
    run = Run(
        cfg=cfg,
        git_dir=str(work / ".git"),
        repo=indexer,
        serving=serving,
        to="https://serving.example",
        spool_root=tmp_path / "spool",
        model=kit.MODEL,
        part_chars=fmt.MIN_PART_CHARS,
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
        "asked",
    ],
)
async def test_each_reason_for_a_complete_snapshot_gives_one(
    world: Any, capsys: pytest.CaptureFixture[str], reason: str
) -> None:
    entry = world.serving.entry
    if reason == "no serving head":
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
    # the records are the rows this instance holds, doc lines and contract facets included
    record = fmt.PathSnapshot.model_validate(body[0])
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
    assert "format_version: this instance writes 2 and the serving deployment reads 1" in err
    assert (
        "shape.embed_exclude: this instance's entry has [] (embed_exclude, else "
        'LOOM_CODE_EMBED_EXCLUDE), the serving entry has ["tests/**"] '
        "(code.repo.add embed_exclude)"
    ) in err
    assert "(code.repo.add index_namespace)" in err
    assert world.serving.batches == {}
    assert not list(world.run.spool_root.rglob("part-*"))


@pytest.mark.parametrize("why", ["lease held", "heal recorded", "other stamps here", "no head"])
async def test_an_entry_that_is_not_settled_here_waits(
    world: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], why: str
) -> None:
    state = world.indexer.state
    if why == "lease held":

        @contextlib.asynccontextmanager
        async def held(name: str, *, ttl_s: float) -> AsyncIterator[None]:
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


async def test_a_head_that_moves_while_it_is_read_is_read_again_once(world: Any) -> None:
    # moved once: read again at the head the state then names
    world.indexer.heads = ["f" * 40]
    assert await code_ship.ship(world.run) == code_ship.SENT
    world.serving.entry["git_head"] = world.commits.second
    world.indexer.heads = ["f" * 40, "f" * 40]
    assert await code_ship.ship(world.run) == code_ship.RETRY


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


async def test_a_mismatch_at_part_0_is_refused_and_the_batch_dropped(
    world: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    world.serving.part0 = Answer(
        422, {"detail": {"code": "INDEXER_MISMATCH", "message": "index shipment refused"}}
    )
    assert await code_ship.ship(world.run) == code_ship.REFUSED
    assert "HTTP 422 INDEXER_MISMATCH: index shipment refused" in capsys.readouterr().err
    assert world.run.spool.pending() is None


async def test_a_busy_deployment_is_asked_again_after_the_wait_it_names(world: Any) -> None:
    waits: list[float] = []
    busy = [Answer(503, {"detail": {"code": "OVERLOADED", "retry_after_s": 60}})] * 2
    serving = world.serving
    call = serving.call

    async def answered(op: str, body: dict[str, Any], *, timeout_s: float) -> Answer:
        if op == "code.paths_ingest" and busy:
            return busy.pop()
        return await call(op, body, timeout_s=timeout_s)

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        await serving.apply(seconds)

    serving.call, world.run.sleep = answered, sleep
    assert await code_ship.ship(world.run) == code_ship.SENT
    assert waits[:2] == [60.0, 60.0]


async def test_a_token_the_deployment_refuses_is_a_refusal(
    world: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    async def refused() -> Answer:
        return Answer(200, {"authenticated": False, "reason": "token expired"})

    world.serving.whoami = refused
    assert await code_ship.ship(world.run) == code_ship.REFUSED
    assert "does not take LOOM_SHIP_TOKEN: token expired" in capsys.readouterr().err


async def test_the_first_parent_check_reads_the_main_line(world: Any) -> None:
    git_dir, c = world.run.git_dir, world.commits
    for ancestor in (c.first, c.second, c.merged, c.third):
        assert await gitrepo.first_parent_ancestor(git_dir, ancestor, c.third)
    # an ancestor through the merge's second parent, a descendant, a commit git lacks
    for other in (c.side, "e" * 40):
        assert not await gitrepo.first_parent_ancestor(git_dir, other, c.third)
    assert not await gitrepo.first_parent_ancestor(git_dir, c.third, c.second)
