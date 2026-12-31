"""The ingest worker's first index and `loom code backfill` of one commit store the same
parser-tier edges and unresolved call sites, against a live ClickHouse and a real git
repository whose files are indexed before the files that define what they use.

Skips without LOOM_CH_HOST (house rule).
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.integration.test_code_backfill_retires_gone_files import _backfill, _commit, _git

pytestmark = pytest.mark.asyncio

ORG = unique_org("firstindex")

# In tree order each reader comes before its provider, and each subclass before its base.
_FILES: dict[str, str | None] = {
    "go.mod": "module example.com/widgets\n\ngo 1.22\n",
    "cmd/main.go": (
        'package main\n\nimport "example.com/widgets/pkg/store"\n\n'
        "func main() {\n\tstore.OpenStore()\n\tlocalHelper()\n}\n"
    ),
    "cmd/zhelper.go": "package main\n\nfunc localHelper() int {\n\treturn 1\n}\n",
    "pkg/store/store.go": "package store\n\nfunc OpenStore() int {\n\treturn 1\n}\n",
    "py/__init__.py": "",
    "py/a_leaf.py": (
        "from py.m_middle import Middle\n\n\nclass Leaf(Middle):\n"
        "    def run(self):\n        self.inherited()\n        return super().described()\n"
    ),
    "py/b_reader.py": (
        "from py.z_base import LIMIT, provide\n\n\ndef read():\n    return provide() + LIMIT\n"
    ),
    "py/m_middle.py": "from py.z_base import Base\n\n\nclass Middle(Base):\n    pass\n",
    "py/z_base.py": (
        "LIMIT = 3\n\n\ndef provide():\n    return 1\n\n\nclass Base:\n"
        "    def inherited(self):\n        return 1\n\n"
        "    def described(self):\n        return 2\n"
    ),
    "web/app.ts": (
        'import { buildRouting, Router } from "./router";\n\n'
        "export class AppRouter extends Router {\n"
        "  start(): number {\n    return buildRouting();\n  }\n}\n"
    ),
    "web/router.ts": (
        "export function buildRouting(): number {\n  return 1;\n}\n\n"
        "export class Router {\n  stop(): number {\n    return 0;\n  }\n}\n"
    ),
}


async def _graph(ns: str) -> tuple[set[tuple[Any, ...]], set[tuple[Any, ...]]]:
    """The namespace's live parser-tier edges and unresolved call sites, less the columns
    that name the namespace or the write, and less the confidence: a round's files resolve
    side by side, so an inherited `self.m()` binds by its name or through its base,
    whichever its base's edge allows first, in either builder."""
    from server.core.ch import get_client

    own = {"namespace", "version", "created_at", "updated_at", "tombstoned_at", "confidence"}
    found = []
    for table in ("code_edges", "code_call_sites_unresolved"):
        rows = await get_client().query_all(
            f"SELECT * FROM loom.{table} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL",
            {"org": ORG, "ns": ns},
        )
        found.append({tuple((k, str(v)) for k, v in r.items() if k not in own) for r in rows})
    return found[0], found[1]


def _entry(root: Path, builder: str) -> Any:
    from server.code.domain.index.repos import RepoConfig

    return RepoConfig(
        org=ORG,
        namespace=f"code-{builder}-{os.urandom(3).hex()}",
        repo="acme/widgets",
        git_dir=str(root / ".git"),
        git_remote="https://github.com/acme/widgets.git",
        git_branch="main",
        path_prefixes=(),
        github_token="",
    )


@pytest.mark.parametrize(("files_per_pass", "behind_s"), [(2, 0), (400, 0), (1, 3600), (2, 3600)])
async def test_the_worker_and_the_backfill_store_the_same_edges(
    ch_client, tmp_path, monkeypatch, files_per_pass, behind_s
) -> None:
    """Also when each slice runs on a worker whose clock is `behind_s` behind the last
    one's: a call that a slice resolves replaces its unresolved row."""
    from server.code.app.index import bootstrap
    from server.code.app.index.pass_budget import git_text_source
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client

    await get_client().connect()
    root = tmp_path / "widgets"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "it@example.com")
    _git(root, "config", "user.name", "it")
    head = _commit(root, _FILES)

    repo = CodeRepo()
    worker, cli = _entry(root, "worker"), _entry(root, "cli")
    clock, behind = time.time_ns, 0
    monkeypatch.setattr(time, "time_ns", lambda: clock() - behind)
    for _ in range(4 * len(_FILES)):
        with git_text_source(worker.git_dir, head):  # as the pass's bootstrap leg runs it
            await bootstrap.index_slice(worker, repo, head, max_files=files_per_pass)
        behind += behind_s * 10**9
        if await repo.get_state(ORG, worker.namespace, "git_head"):
            break
    behind = 0
    assert await repo.get_state(ORG, worker.namespace, "git_head") == head
    assert await _backfill(monkeypatch, cli, head) == 0

    edges, unresolved = await _graph(worker.namespace)
    cli_edges, cli_unresolved = await _graph(cli.namespace)
    assert cli_edges
    assert edges == cli_edges
    assert unresolved == cli_unresolved


async def test_a_branch_that_grows_every_pass_still_ends_its_first_index(
    ch_client, tmp_path, monkeypatch
) -> None:
    """Through the pass's own leg: a file is added, and an earlier one deleted, between
    slices. The index ends at the commit it began at, with that commit's edges."""
    from types import SimpleNamespace

    from server.code.app.index import bootstrap, ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.settings import settings

    await get_client().connect()
    root = tmp_path / "widgets"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "it@example.com")
    _git(root, "config", "user.name", "it")
    first = tip = _commit(root, _FILES)
    monkeypatch.setattr(settings, "code_bootstrap_files_per_pass", 2)
    repo, worker, cli = CodeRepo(), _entry(root, "worker"), _entry(root, "cli")
    result, passes = CodeIngestResult(), 0
    while not await repo.get_state(ORG, worker.namespace, "git_head"):
        passes += 1
        assert passes <= 2 * len(_FILES), "the first index never ends"
        plan = SimpleNamespace(cfg=worker, repo=repo, head=tip)
        await ingest_pass._bootstrap_leg(plan, result, SimpleNamespace(stop_after=None))
        gone = {"cmd/main.go": None} if passes == len(_FILES) // 2 + 2 else {}  # mid edge pass
        tip = _commit(root, {f"aa{passes}.go": "package aa\n"} | gone)
    assert await repo.get_state(ORG, worker.namespace, "git_head") == first != tip
    assert await repo.get_state(ORG, worker.namespace, bootstrap.HEAD_KEY) == ""
    assert result.errors == [] and result.files_done >= 2 * len(_FILES)
    assert await _backfill(monkeypatch, cli, first) == 0
    assert await _graph(worker.namespace) == await _graph(cli.namespace)


async def test_a_call_one_slice_retired_and_a_slower_worker_declines_again_is_live(
    ch_client, tmp_path, monkeypatch
) -> None:
    """The retired row of the call is not among the live rows a slice reads: the slice of
    a worker whose clock is behind still writes the call above it."""
    from server.code.app.index import bootstrap
    from server.code.app.index.pass_budget import git_text_source
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client

    await get_client().connect()
    root = tmp_path / "widgets"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "it@example.com")
    _git(root, "config", "user.name", "it")
    head = _commit(root, {"a.py": "def read():\n    return missing()\n", "b.py": "X = 1\n"})
    repo, worker = CodeRepo(), _entry(root, "worker")

    async def slice_() -> None:
        with git_text_source(worker.git_dir, head):
            await bootstrap.index_slice(worker, repo, head, max_files=2)

    await slice_()  # both files indexed, `missing()` declined
    declined = (await _graph(worker.namespace))[1]
    assert declined
    clock = time.time_ns
    monkeypatch.setattr(time, "time_ns", lambda: clock() + 3600 * 10**9)
    misses = await repo.live_call_misses_for_path(ORG, worker.namespace, "a.py")
    await repo.insert_rows(
        "code_call_sites_unresolved",
        [repo.tombstone_of("code_call_sites_unresolved", m) for m in misses],
    )
    assert not (await _graph(worker.namespace))[1]
    monkeypatch.setattr(time, "time_ns", clock)
    await slice_()
    assert await repo.get_state(ORG, worker.namespace, "git_head") == head
    assert (await _graph(worker.namespace))[1] == declined
