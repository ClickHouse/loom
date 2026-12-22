"""A backfill that writes the first watermark moves a `queued` entry on.

`code.repo.add` sets the stage `queued` and the worker's first-build slices move it. A
namespace a backfill indexed first has a watermark, so no slice runs and
`maybe_finish_embedding` ignores `queued`: the backfill writes the stage itself, by the
rule the slices end on. A configured entry in `cloning` has the same history and takes the
same rule; an entry in any other stage keeps the stage its writer set.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any

import pytest

from server.cli import code_backfill
from server.code.domain.index.state import STAGE_KEY
from tests.unit.test_cli_backfill_second_pass import _backfill, _harness

# What `_harness` stubs and a run over a real commit (`_checkout`) puts back
_BACKFILL_PATHS, _HELD_BATCH = code_backfill._backfill_paths, code_backfill._held_batch
_ABANDONED = f"{'e' * 40}..{'d' * 40}:3"


def _coverage(store: Any, embeddable: int, embedded: int) -> None:
    async def _embed_coverage(_org: str, _ns: str) -> tuple[int, int]:
        return embeddable, embedded

    store.chunk_embed_coverage = _embed_coverage


def test_a_queued_entry_leaves_queued_when_the_backfill_completes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    _coverage(store, embeddable=10, embedded=10)
    assert _backfill() == 0
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == "ready"


def test_a_queued_entry_with_vectors_missing_goes_to_embedding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    _coverage(store, embeddable=10, embedded=0)
    assert _backfill() == 0
    assert store.state[STAGE_KEY] == "embedding"


@pytest.mark.parametrize("stage", ["indexing", "ready", "error", "failed", ""])
def test_an_entry_in_another_stage_is_not_touched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, stage: str
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    if stage:
        store.state[STAGE_KEY] = stage
    _coverage(store, embeddable=10, embedded=10)
    assert _backfill() == 0
    assert store.state.get(STAGE_KEY, "") == stage


@pytest.mark.parametrize(("embedded", "stage"), [(10, "ready"), (0, "embedding")])
def test_a_configured_entry_stuck_in_cloning_moves_on_when_the_backfill_completes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, embedded: int, stage: str
) -> None:
    """The first index of a configured entry came from a backfill, so no worker pass
    clones or builds it, and nothing else moves it out of `cloning`."""
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "cloning"
    _coverage(store, embeddable=10, embedded=embedded)
    assert _backfill() == 0
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == stage


@pytest.mark.parametrize(("embedded", "stage"), [(10, "ready"), (0, "embedding")])
def test_a_backfill_rerun_moves_a_configured_entry_with_a_watermark_out_of_cloning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, embedded: int, stage: str
) -> None:
    """An earlier run wrote the watermark and left `cloning`: the rerun settles the stage."""
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state["git_head"] = "e" * 40
    store.state[STAGE_KEY] = "cloning"
    _coverage(store, embeddable=10, embedded=embedded)
    assert _backfill() == 0
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == stage


def test_a_registry_entry_in_cloning_is_left_to_the_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The worker clones and builds a registry entry's first index, and its `cloning`
    stage is the clone in progress."""
    from tests.unit.code_fixtures import repo_config

    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    registry = repo_config(org="acme", namespace="code-x", git_dir=str(tmp_path), source="registry")
    monkeypatch.setattr("server.cli.code_backfill._repo_cfg", lambda _a: registry)
    store.state[STAGE_KEY] = "cloning"
    _coverage(store, embeddable=10, embedded=10)
    assert _backfill() == 0
    assert store.state[STAGE_KEY] == "cloning"


@pytest.mark.parametrize(
    "run",
    [{"paths_file": "repair.txt"}, {"embedding_model_suffix": "-twin"}],
    ids=["repair", "twin"],
)
def test_a_run_that_writes_no_watermark_leaves_queued_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, run: dict[str, Any]
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    _coverage(store, embeddable=10, embedded=10)
    if "paths_file" in run:
        (tmp_path / "repair.txt").write_text("a.py\n")
        run = {"paths_file": str(tmp_path / "repair.txt")}
    assert _backfill(**run) == 0
    assert store.state[STAGE_KEY] == "queued"


def _sample_of_two_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """The checkout holds a.py and b.py; `--limit` cuts the listing as the real one does."""
    from server.cli import code_backfill

    async def _paths(_cfg: Any, args: Any, _head: str) -> tuple[list[str], list[str] | None]:
        paths = ["a.py", "b.py"]
        return (paths[: args.limit], None) if args.limit else (paths, list(paths))

    monkeypatch.setattr(code_backfill, "_backfill_paths", _paths)


def test_a_limited_first_backfill_writes_no_watermark_and_leaves_queued(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, plan = _harness(monkeypatch, tmp_path, ["a.py", "b.py"])
    _sample_of_two_files(monkeypatch)
    store.state[STAGE_KEY] = "queued"
    # the one indexed file has no embeddable chunk: coverage reads as complete
    _coverage(store, embeddable=0, embedded=0)
    assert _backfill(limit=1) == 0
    assert plan["batches"] == ["a.py"]
    assert not store.state.get("git_head")
    assert store.state[STAGE_KEY] == "queued"


@pytest.mark.parametrize("limit", [0, 1], ids=["full", "sample"])
def test_only_a_full_backfill_clears_the_commits_that_left_the_branch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, limit: int
) -> None:
    """A full run reads every file at the head again, so no row an abandoned commit left
    stays and `abandoned_slice` clears. A `--limit` sample leaves files out and keeps it."""
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py", "b.py"])
    _sample_of_two_files(monkeypatch)
    abandoned = f"{'e' * 40}..{'d' * 40}:3"
    store.state["git_head"] = "e" * 40
    store.state["abandoned_slice"] = abandoned
    _coverage(store, embeddable=0, embedded=0)
    assert _backfill(limit=limit) == 0
    assert store.state["git_head"] == "f" * 40
    assert store.state["abandoned_slice"] == ("" if not limit else abandoned)


def test_a_limited_backfill_of_an_indexed_entry_keeps_its_stage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py", "b.py"])
    _sample_of_two_files(monkeypatch)
    store.state["git_head"] = "e" * 40
    store.state[STAGE_KEY] = "queued"
    _coverage(store, embeddable=0, embedded=0)
    assert _backfill(limit=1) == 0
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == "queued"


def test_the_coverage_is_read_with_sequential_consistency(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from server.core.ch import sequential_reads_active

    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    seen: list[bool] = []

    async def _embed_coverage(_org: str, _ns: str) -> tuple[int, int]:
        seen.append(sequential_reads_active())
        return 10, 10

    store.chunk_embed_coverage = _embed_coverage
    assert _backfill() == 0
    assert seen == [True]


@pytest.mark.parametrize(("embedded", "stage"), [(10, "ready"), (0, "embedding")])
def test_a_worker_pass_finishes_the_embedding_stage_a_failed_coverage_read_left(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, embedded: int, stage: str
) -> None:
    from server.code.app.index.bootstrap import maybe_finish_embedding
    from tests.unit.code_fixtures import repo_config

    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    reads = 0

    async def _embed_coverage(_org: str, _ns: str) -> tuple[int, int]:
        nonlocal reads
        reads += 1
        if reads == 1:
            raise RuntimeError("replica unavailable")
        return 10, embedded

    store.chunk_embed_coverage = _embed_coverage
    with pytest.raises(RuntimeError, match="replica unavailable"):
        _backfill()
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == "embedding"

    cfg = repo_config(org="acme", namespace="code-x", git_dir="/nowhere.git", path_prefixes=())
    assert asyncio.run(maybe_finish_embedding(cfg, store)) == stage
    assert store.state[STAGE_KEY] == stage


def _lagging_replica(store: Any, embeddable: int, embedded: int) -> None:
    """An ordinary read answers from a replica that has not seen the chunks yet and finds
    none; a sequential read finds them all."""

    async def _embed_coverage(_org: str, _ns: str) -> tuple[int, int]:
        from server.core.ch import sequential_reads_active

        return (embeddable, embedded) if sequential_reads_active() else (0, 0)

    store.chunk_embed_coverage = _embed_coverage


def test_a_worker_pass_reads_the_coverage_with_sequential_consistency(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """A failed coverage read after a full backfill leaves `embedding`; the worker pass
    that recovers it must not take a lagging replica's empty answer for full coverage."""
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "embedding"
    store.state["git_head"] = "f" * 40
    _lagging_replica(store, embeddable=10, embedded=0)
    assert _worker_pass(store) == "embedding"
    assert store.state[STAGE_KEY] == "embedding"


def test_a_worker_pass_still_finishes_the_stage_when_the_vectors_are_there(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "embedding"
    store.state["git_head"] = "f" * 40
    _lagging_replica(store, embeddable=10, embedded=10)
    assert _worker_pass(store) == "ready"
    assert store.state[STAGE_KEY] == "ready"


@pytest.mark.parametrize(("embedded", "stage"), [(10, "ready"), (0, "embedding")])
def test_a_backfill_rerun_settles_an_entry_already_in_embedding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, embedded: int, stage: str
) -> None:
    """The run before it wrote `embedding` and the watermark, then lost the coverage read:
    the stage is no longer `queued`, and the rerun settles it all the same."""
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "embedding"
    _lagging_replica(store, embeddable=10, embedded=embedded)
    assert _backfill() == 0
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == stage


def _lagging_stage(store: Any) -> None:
    """An ordinary read answers from a replica that has not seen the stage row yet and
    finds no stage; a sequential read finds it."""
    read = store.get_state

    async def _get_state(org: str, ns: str, key: str) -> str:
        from server.core.ch import sequential_reads_active

        if key == STAGE_KEY and not sequential_reads_active():
            return ""
        return str(await read(org, ns, key))

    store.get_state = _get_state


@pytest.mark.parametrize(("embedded", "stage"), [(10, "ready"), (0, "embedding")])
def test_a_full_backfill_moves_a_queued_entry_a_lagging_replica_hides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, embedded: int, stage: str
) -> None:
    """Another replica just wrote `queued`. A run that took the lagging answer for no
    stage would write the watermark and leave `queued`, which no pass moves on."""
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    _lagging_stage(store)
    _coverage(store, embeddable=10, embedded=embedded)
    assert _backfill() == 0
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == stage


def test_a_limited_backfill_does_not_settle_an_entry_in_embedding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py", "b.py"])
    _sample_of_two_files(monkeypatch)
    store.state["git_head"] = "e" * 40
    store.state[STAGE_KEY] = "embedding"
    _coverage(store, embeddable=10, embedded=10)
    assert _backfill(limit=1) == 0
    assert store.state[STAGE_KEY] == "embedding"


def _worker_pass(store: Any) -> str:
    from server.code.app.index.bootstrap import maybe_finish_embedding
    from tests.unit.code_fixtures import repo_config

    cfg = repo_config(org="acme", namespace="code-x", git_dir="/nowhere.git", path_prefixes=())
    return asyncio.run(maybe_finish_embedding(cfg, store))


def test_a_worker_pass_does_not_certify_a_sample_an_older_build_left_queued(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """An older build's `--limit 1` run wrote `git_head` and left the stage `queued`. The
    checkout holds two files and only the first is indexed and embedded, so the coverage
    of the rows that exist reads as full: the worker must not call that `ready`."""
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py", "b.py"])
    store.state["git_head"] = "f" * 40
    store.state[STAGE_KEY] = "queued"
    _coverage(store, embeddable=10, embedded=10)
    assert _worker_pass(store) == ""
    assert store.state[STAGE_KEY] == "queued"


def test_a_full_backfill_settles_the_entry_an_older_sample_left_queued(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, plan = _harness(monkeypatch, tmp_path, ["a.py", "b.py"])
    _sample_of_two_files(monkeypatch)
    store.state["git_head"] = "e" * 40
    store.state[STAGE_KEY] = "queued"
    _coverage(store, embeddable=10, embedded=10)
    assert _worker_pass(store) == ""
    assert store.state[STAGE_KEY] == "queued"
    assert _backfill() == 0
    assert plan["batches"] == ["a.py"]  # one batch holds both files
    assert store.state["git_head"] == "f" * 40
    assert store.state[STAGE_KEY] == "ready"


def test_a_full_backfill_publishes_the_stage_before_the_watermark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.state[STAGE_KEY] = "queued"
    seen: list[str] = []
    write = store.set_state

    async def _set_state(org: str, ns: str, key: str, value: str, **k: Any) -> None:
        if key == "git_head":
            seen.append(store.state.get(STAGE_KEY, ""))
        await write(org, ns, key, value, **k)

    store.set_state = _set_state
    _coverage(store, embeddable=10, embedded=10)
    assert _backfill() == 0
    assert seen == ["embedding"]


def test_a_full_backfill_publishes_the_tree_before_the_watermark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The watermark write finds the head's tree already published, so the first
    compiler-tier pass after a backfill judges that tree and not every tier."""
    from server.code.app.index import producer_inference as pi
    from tests.unit.code_fixtures import repo_config

    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])

    async def _tree(_cfg: Any, _sha: str) -> list[str]:
        return ["python"]

    monkeypatch.setattr(pi, "commit_producers", _tree)
    seen: list[str] = []
    write = store.set_state

    async def _set_state(org: str, ns: str, key: str, value: str, **k: Any) -> None:
        if key == "git_head":
            seen.append(store.state.get(pi.TREE_KEY, ""))
        await write(org, ns, key, value, **k)

    store.set_state = _set_state
    _coverage(store, embeddable=10, embedded=10)
    assert _backfill() == 0
    cfg = repo_config(org="acme", namespace="code-x", git_dir=str(tmp_path))
    assert seen == [f"{'f' * 40}:{pi.tree_scope(cfg)}:python"]


def test_a_backfill_whose_default_namespace_is_another_entry_s_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """No --namespace, and the default namespace code-scalar has no entry, so `_repo_cfg`
    takes the first one, code-x. The run would publish the tree under code-x and move
    git_head under code-scalar, so neither namespace would hold the pair. It exits before
    it writes and names the entry to pass."""
    from server.code.app.index import producer_inference
    from server.settings import settings

    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    writes: list[tuple[str, str]] = []
    kept = store.set_state

    async def set_state(org: str, ns: str, key: str, value: str, **k: Any) -> None:
        writes.append((ns, key))
        await kept(org, ns, key, value, **k)

    async def publish_tree(_repo: Any, cfg: Any, _sha: str, **_k: Any) -> None:
        writes.append((cfg.namespace, "tree_producers"))

    monkeypatch.setattr(store, "set_state", set_state)
    monkeypatch.setattr(producer_inference, "publish_tree", publish_tree)
    monkeypatch.setattr(settings, "code_namespace", "code-scalar")
    exits: list[str] = []
    try:
        _backfill(namespace=None)
    except SystemExit as e:
        exits.append(str(e))
    assert writes == []
    assert len(exits) == 1 and "pass --namespace code-x" in exits[0]


@pytest.mark.parametrize("resumed", [False, True], ids=["retirement-fails", "run-resumed"])
def test_a_full_backfill_keeps_the_abandoned_commits_until_one_run_reads_and_retires_all(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, resumed: bool
) -> None:
    """After a rewind new.py, a file only the abandoned commit had, is still live. A run of
    100 files whose retirement of new.py fails, or a run that resumed past files an
    earlier run read, exits 0 and keeps `abandoned_slice`. The rerun that reads every
    file and retires new.py clears it."""
    from server.code.app.index import ingest

    paths = [f"f{i}.py" for i in range(100)]
    store, _plan = _harness(monkeypatch, tmp_path, paths)
    abandoned = f"{'e' * 40}..{'d' * 40}:3"
    store.live = [*paths, "new.py"]
    store.state.update({"git_head": "e" * 40, "abandoned_slice": abandoned})
    if resumed:
        store.state["backfill_cursor:index"] = "50"
    _coverage(store, embeddable=0, embedded=0)
    failing = [not resumed]

    async def tombstone(
        _repo: Any, _org: str, _ns: str, *, path: str, embedding_model: str, **_: Any
    ) -> None:
        if failing[0]:
            raise TimeoutError("insert timed out")
        store.live.remove(path)

    monkeypatch.setattr(ingest, "tombstone_file", tombstone)
    assert _backfill() == 0
    assert store.state["abandoned_slice"] == abandoned
    assert ("new.py" in store.live) is not resumed
    failing[0] = False
    assert _backfill() == 0
    assert "new.py" not in store.live
    assert store.state["abandoned_slice"] == ""


def _checkout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, files: dict[str, str | None], **entry: Any
) -> tuple[Any, Path]:
    """`_harness` over a real commit of `files`: the run lists the commit's paths and reads
    its rules and its blobs as the command does. The index holds an abandoned commit."""
    from server.code.app.index import denylist, ingest
    from server.code.app.index.ingest_stats import FileIngestStats
    from server.settings import settings
    from tests.unit.code_fixtures import repo_config
    from tests.unit.test_code_repo_indexing_knobs import _commit

    load_denylist = denylist.load_denylist
    store, _plan = _harness(monkeypatch, tmp_path, [])
    work = tmp_path / "work"
    work.mkdir()
    head = _commit(work, files)
    cfg = repo_config(org="acme", namespace="code-x", git_dir=str(work / ".git"), **entry)

    async def at_head(*_a: Any) -> str:
        return head

    async def ingest_file(*_a: Any, path: str, denylist: Any, **_k: Any) -> FileIngestStats:
        return FileIngestStats(path=path, excluded=denylist.reason(path))

    monkeypatch.setattr(code_backfill, "_repo_cfg", lambda _a: cfg)
    monkeypatch.setattr(code_backfill, "_backfill_head", at_head)
    monkeypatch.setattr(code_backfill, "_backfill_paths", _BACKFILL_PATHS)
    monkeypatch.setattr(code_backfill, "_held_batch", _HELD_BATCH)
    monkeypatch.setattr(denylist, "load_denylist", load_denylist)
    monkeypatch.setattr(ingest, "ingest_file", ingest_file)
    monkeypatch.setattr(settings, "code_ingest_round_files", 0)
    store.state.update({"git_head": "e" * 40, "abandoned_slice": _ABANDONED})
    _coverage(store, embeddable=0, embedded=0)
    return store, work


def _object(work: Path, text: str) -> Path:
    from server.code.domain.git_blob import blob_sha

    oid = blob_sha(text.encode())
    return work / ".git" / "objects" / oid[:2] / oid[2:]


def test_a_full_backfill_keeps_the_abandoned_commits_while_a_listed_blob_is_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The head's tree lists x.py and the mirror has no blob for it: the abandoned commit's
    row of x.py can still be live, though no file failed. The rerun that reads x.py clears
    `abandoned_slice`."""
    store, work = _checkout(monkeypatch, tmp_path, {"x.py": "x = 1\n"})
    blob = _object(work, "x = 1\n")
    kept = blob.read_bytes()
    blob.unlink()
    assert _backfill() == 0
    assert store.state["abandoned_slice"] == _ABANDONED
    assert "the mirror has no blob for 1 listed files" in capsys.readouterr().err
    blob.write_bytes(kept)
    assert _backfill() == 0
    assert store.state["abandoned_slice"] == ""


@pytest.mark.parametrize("how", ["timeout", "missing"])
def test_a_full_backfill_keeps_the_abandoned_commits_until_it_reads_the_head_s_rules(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    """The entry indexes src/ and the root ignore file refuses src/x.py. A run that cannot
    read that file indexes src/x.py, so it keeps `abandoned_slice`. The rerun that reads it
    clears the row."""
    from server.code.app.index import gitrepo

    files: dict[str, str | None] = {
        "src/x.py": "x = 1\n",
        "src/y.py": "y = 1\n",
        ".loomignore": "src/x.py\n",
    }
    store, work = _checkout(monkeypatch, tmp_path, files, path_prefixes=("src/",))
    failing = [how == "timeout"]
    show_file = gitrepo.show_file

    async def flaky(git_dir: str, sha: str, path: str, max_bytes: int = 0) -> bytes | None:
        if failing[0] and path == ".loomignore":
            raise gitrepo.GitTimedOut(f"git cat-file {path} timed out")
        return await show_file(git_dir, sha, path, max_bytes=max_bytes)

    monkeypatch.setattr(gitrepo, "show_file", flaky)
    blob = _object(work, "src/x.py\n")
    kept = blob.read_bytes()
    if how == "missing":
        blob.unlink()
    assert _backfill() == 0
    assert store.state["abandoned_slice"] == _ABANDONED
    assert "a process could not read the ignore file" in capsys.readouterr().err
    failing[0] = False
    if how == "missing":
        blob.write_bytes(kept)
    assert _backfill() == 0
    assert store.state["abandoned_slice"] == ""


@pytest.mark.parametrize("phase", ["index", "edges"])
def test_a_worker_process_without_the_head_s_rules_keeps_the_abandoned_commits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, phase: str
) -> None:
    """Each `--workers` process reads the rules itself and says in its batches' counters
    when it could not: in either pass such a process can write a row the rules refuse."""
    store, _plan = _harness(monkeypatch, tmp_path, [f"f{i}.py" for i in range(100)])
    unread = {"rules_unread": 1}

    def counted(counters: dict[str, int], of: str) -> dict[str, int]:
        return counters | (unread if of == phase else {})

    class _Workers:
        async def index_batches(self, batches: list[tuple[int, list[str]]]) -> Any:
            for b, paths in batches:
                yield b, paths, counted(code_backfill.index_counters(), "index"), ""

    async def edges(*_a: Any, **_k: Any) -> dict[str, int]:
        return counted(code_backfill.edge_counters(), "edges")

    monkeypatch.setattr(
        code_backfill, "_workers_for", lambda *_a: contextlib.nullcontext(_Workers())
    )
    monkeypatch.setattr(code_backfill, "_second_edge_pass", edges)
    store.state.update({"git_head": "e" * 40, "abandoned_slice": _ABANDONED})
    _coverage(store, embeddable=0, embedded=0)
    assert _backfill(workers=2) == 0
    assert store.state["abandoned_slice"] == _ABANDONED
    unread.clear()
    assert _backfill(workers=2) == 0
    assert store.state["abandoned_slice"] == ""


def test_each_batch_of_a_process_without_the_head_s_rules_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    async def rounds(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(code_backfill, "_backfill_batch_rounds", rounds)
    cfg = SimpleNamespace(git_dir="repo.git", embed_reuse_from="")
    parts: tuple[Any, ...] = (
        object(),
        cfg,
        SimpleNamespace(),
        "o",
        "ns",
        "a" * 40,
        "m",
        None,
        None,
    )
    run = code_backfill._Run(*parts, asyncio.Semaphore(1), rules_read=False)

    async def go() -> None:
        assert await run.batch(["a.py"]) == ""
        assert await run.edge_batch(["a.py"]) == ""

    asyncio.run(go())
    assert run.counters["rules_unread"] == 1
    assert run.edges["rules_unread"] == 1


def test_a_full_backfill_retires_a_file_a_lagging_replica_hides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The abandoned commit wrote new.py, which the head lacks, and a replica behind it does
    not list new.py. The run retires it before it clears `abandoned_slice`, and reads the
    rows to retire sequentially too."""
    from server.code.app.index import ingest
    from server.core.ch import sequential_reads_active

    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    live = ["a.py", "new.py"]

    async def file_identities(_org: str, _ns: str) -> list[tuple[str, str, str]]:
        return [(p, "", "") for p in live if p != "new.py" or sequential_reads_active()]

    async def tombstone(*_a: Any, path: str, **_k: Any) -> None:
        if sequential_reads_active():
            live.remove(path)

    store.file_identities = file_identities
    monkeypatch.setattr(ingest, "tombstone_file", tombstone)
    store.state.update({"git_head": "e" * 40, "abandoned_slice": _ABANDONED})
    _coverage(store, embeddable=0, embedded=0)
    assert _backfill() == 0
    assert live == ["a.py"]
    assert store.state["abandoned_slice"] == ""


def test_a_full_backfill_retires_a_path_with_rows_and_no_file_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The abandoned commit's round wrote new.py's chunk and ended before its file row, so
    no listing of the file rows names it. The run retires it before it clears
    `abandoned_slice`."""
    from server.code.app.index import ingest

    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    store.unlisted = {"new.py"}
    retired: list[str] = []

    async def retire(*_a: Any, path: str, **_k: Any) -> None:
        retired.append(path)

    monkeypatch.setattr(ingest, "retire_file", retire)
    store.state.update({"git_head": "e" * 40, "abandoned_slice": _ABANDONED})
    _coverage(store, embeddable=0, embedded=0)
    assert _backfill() == 0
    assert retired == ["new.py"]
    assert store.state["abandoned_slice"] == ""


@pytest.mark.parametrize("abandoned", [_ABANDONED, ""], ids=["abandoned-commit", "none"])
def test_a_backfill_s_batches_read_sequentially_while_a_commit_waits_to_be_settled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, abandoned: str
) -> None:
    """An ingest retires only the rows it reads as live. A replica behind the abandoned
    commit hides that commit's rows, and may not show `abandoned_slice` itself yet."""
    from server.core.ch import sequential_reads_active

    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    read, fresh = store.get_state, []

    async def get_state(org: str, ns: str, key: str) -> str:
        if key == "abandoned_slice" and not sequential_reads_active():
            return ""
        return str(await read(org, ns, key))

    async def batch(*_a: Any, **_k: Any) -> str:
        fresh.append(sequential_reads_active())
        return ""

    store.get_state = get_state
    monkeypatch.setattr(code_backfill, "_held_batch", batch)
    store.state.update({"git_head": "e" * 40, "abandoned_slice": abandoned})
    _coverage(store, embeddable=0, embedded=0)
    assert _backfill() == 0
    assert fresh == [bool(abandoned)]
    assert store.state["abandoned_slice"] == ""


def test_a_full_backfill_keeps_a_commit_that_leaves_the_branch_while_it_indexes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The ingest worker runs beside a backfill. A commit that left the branch after the run
    read a file may have written that file since: the run clears the commits it started
    with and leaves this one to the ingest pass."""
    store, _plan = _harness(monkeypatch, tmp_path, ["a.py"])
    later = f"{'f' * 40}..{'c' * 40}:1"

    async def batch(*_a: Any, **_k: Any) -> str:
        store.state["abandoned_slice"] = f"{later};{_ABANDONED}"
        return ""

    monkeypatch.setattr(code_backfill, "_held_batch", batch)
    store.state.update({"git_head": "e" * 40, "abandoned_slice": _ABANDONED})
    _coverage(store, embeddable=0, embedded=0)
    assert _backfill() == 0
    assert store.state["abandoned_slice"] == later
    assert "a commit left the branch while the run indexed" in capsys.readouterr().err
