"""`loom code ship` from an indexer instance's rows to the entry of a serving deployment,
both on this run's stores, under the authority the run is of: ClickHouse alone in the
integration parts, the Postgres authority in the `integration-postgres` job.

The indexer is an operator entry of LOOM_CODE_REPOS_JSON over a real git repository,
built by the ingest pass, whose namespace is not the one `code.repo.add` would derive
and whose `embed_exclude` comes from the scalar setting. The serving entry is an
external entry of the same namespace and fields in another org, added through
`code.repo.add`. The serving deployment's ops are their handlers in this process, and
each wait of the sender runs one pass of the apply worker. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

_REPO = "acme/shiplab"
_FIRST = {
    "src/ledger.py": b'''class Ledger:
    """Entries posted against one account."""

    def post(self, amount):
        """Post an amount and return the new balance."""
        self.balance = getattr(self, "balance", 0) + amount
        return self.balance


def settle(ledger, amounts):
    for amount in amounts:
        ledger.post(amount)
    return ledger
''',
    "src/report.py": b'''from src.ledger import settle


def monthly_report(ledger, amounts):
    """Settle the month's amounts and describe the balance."""
    return f"balance {settle(ledger, amounts).balance}"
''',
    "fixtures/sample.py": b"def sample_ledger_amounts():\n    return [1, 2, 3]\n",
}
_SECOND = {
    "src/ledger.py": _FIRST["src/ledger.py"].replace(b"return ledger", b"return ledger.balance"),
    "src/audit.py": b'''def audit_ledger(ledger):
    """Whether the ledger's balance is never negative."""
    return ledger.balance >= 0
''',
}


def _git(work: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(work: Path, files: dict[str, bytes], mirror: Path) -> str:
    for path, body in files.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_bytes(body)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "change")
    _git(work, "push", "-q", str(mirror), "HEAD:refs/heads/main")
    return _git(work, "rev-parse", "HEAD")


class _Deployment:
    """The serving deployment in this process: each op is its handler, and an error is
    its status and detail, as the HTTP transport answers it. From part `cut_from` on, a
    part gets no answer, as when the connection drops; `before_part` runs before each
    part is taken."""

    def __init__(self, org: str) -> None:
        self.org = org
        self.sent: list[int] = []
        self.cut_from: int | None = None
        self.before_part: Callable[[dict[str, Any]], Any] | None = None

    async def whoami(self) -> Any:
        from server.cli.code_ship import Answer

        return Answer(200, {"authenticated": True, "org": self.org})

    async def call(self, op: str, body: dict[str, Any], *, timeout_s: float) -> Any:
        from server.cli.code_ship import Answer
        from server.code.api.models_paths import CodePathsIngestInput, CodePathsStatusInput
        from server.code.app.paths_ingest import handle_code_paths_ingest, handle_code_paths_status
        from server.core.errors import LoomServerError

        try:
            if op == "code.paths_status":
                out = await handle_code_paths_status(CodePathsStatusInput(**body))
            else:
                assert op == "code.paths_ingest", op
                if self.cut_from is not None and body["seq"] >= self.cut_from:
                    return Answer(0, {"detail": "connection reset"})
                self.sent.append(int(body["seq"]))
                if self.before_part is not None:
                    await self.before_part(body)
                out = await handle_code_paths_ingest(CodePathsIngestInput(**body))
        except LoomServerError as e:
            return Answer(e.status_code, {"detail": e.to_detail()})
        return Answer(200, out.model_dump(mode="json"))


@pytest.fixture
async def world(ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The indexer's operator entry at the first commit, built and settled, and the
    serving org's external entry of the same namespace, with no index yet."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.app.index import ingest_pass
    from server.code.app.index import repo_registry as reg
    from server.code.domain.index import repos
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.embedding.fake import FakeNGramEmbedder
    from server.operations.base import Role
    from server.settings import settings

    await get_client().connect()
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    indexer, serving = unique_org("ship-indexer"), unique_org("ship-serving")
    ns = f"shiplab-{indexer[-8:]}"
    mirror = tmp_path / "mirrors" / "shiplab.git"
    mirror.parent.mkdir()
    _git(mirror.parent, "init", "-q", "--bare", "-b", "main", str(mirror))
    entry = {
        "org": indexer,
        "namespace": ns,
        "repo": _REPO,
        "git_dir": str(mirror),
        "git_branch": "main",
    }
    for name, value in {
        "code_intel_enabled": True,
        "code_self_service_enabled": True,
        "code_paths_apply_enabled": True,
        "code_repos_root": str(tmp_path / "mirrors"),
        "code_repos_json": json.dumps([entry]),
        "code_embed_exclude": "fixtures/*",
        # the hourly reconcile would heal what these cases measure
        "code_reconcile_enabled": False,
        "code_scip_lock_dir": str(tmp_path / "locks"),
    }.items():
        monkeypatch.setattr(settings, name, value)

    async def fetched(*_a: Any) -> bool:
        return True  # the test pushes to the mirror

    async def no_prefetch(*_a: Any) -> int:
        return 0

    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: embedder)
    monkeypatch.setattr("server.code.app.index.paths_apply.bootstrap_embedder", lambda: embedder)
    monkeypatch.setattr(ingest_pass, "fetch_entry", fetched)
    monkeypatch.setattr(ingest_pass, "prefetch_mirrors", no_prefetch)
    reg.reset_for_tests()
    await reg.refresh_db_repos(force=True)
    cfg = repos.repo_for_namespace(indexer, ns)
    assert cfg is not None and cfg.namespace != reg.namespace_for(_REPO, "main")
    assert cfg.embed_exclude == ("fixtures/*",)

    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    store = CodeRepo()
    first = _commit(work, _FIRST, mirror)
    await _build(store, cfg, first)
    # the pass records the extractor stamps the build's rows are at
    await asyncio.wait_for(ingest_pass.run_pass(indexer, ns), 120)

    set_current_auth(
        AuthInfo(
            subject="ops@example.com",
            org=serving,
            namespaces=("*",),
            roles=(Role.PLATFORM_ADMIN,),
            is_service_account=True,
        )
    )
    try:
        await repo_admin.handle_code_repo_add(
            CodeRepoAddInput(
                org=serving,
                repo=_REPO,
                branch="main",
                indexer="external",
                index_namespace=ns,
                embed_exclude=["fixtures/*"],
                exclude_generated=False,
                ignore_file=".loomignore",
            )
        )
    finally:
        set_current_auth(None)
    await reg.refresh_db_repos(force=True)
    held = repos.repo_for_namespace(serving, ns)
    assert held is not None and repos.externally_indexed(held)

    deployment = _Deployment(serving)
    yield SimpleNamespace(
        store=store,
        cfg=cfg,
        ns=ns,
        indexer=indexer,
        serving=serving,
        work=work,
        mirror=mirror,
        embedder=embedder,
        deployment=deployment,
        spool=tmp_path / "spool",
        first=first,
    )
    reg.reset_for_tests()


async def _build(store: Any, cfg: Any, sha: str) -> None:
    """A full build of one commit, as `loom code backfill` leaves it."""
    from server.code.app.index import gitrepo
    from server.code.app.index.ingest import ingest_file
    from server.embedding.embedder import get_embedder

    embedder = get_embedder()
    for edges_only in (False, True):
        for path in sorted(await gitrepo.ls_tree(cfg.git_dir, sha, cfg.path_prefixes)):
            await ingest_file(
                store,
                cfg.org,
                cfg.namespace,
                path=path,
                source=await gitrepo.show_file(cfg.git_dir, sha, path),
                commit_sha=sha,
                embedding_model=embedder.model_name,
                embedder=embedder,
                edges_only=edges_only,
            )
    await store.set_state(cfg.org, cfg.namespace, "git_head", sha)


async def _apply_once(_seconds: float) -> None:
    """Each wait of the sender: one pass of the apply worker."""
    from server.code.workers import paths_apply

    result = await paths_apply.run_pass()
    assert result.errors == [], result.errors


async def _ship(w: Any, capsys: pytest.CaptureFixture[str], **options: Any) -> tuple[int, list]:
    """One `loom code ship` run: its exit code and the JSON lines it printed."""
    from server.cli import code_ship

    capsys.readouterr()
    run = code_ship.Run(
        cfg=w.cfg,
        git_dir=w.cfg.git_dir,
        repo=w.store,
        serving=w.deployment,
        to="https://serving.example",
        spool_root=w.spool,
        model=w.embedder.model_name,
        part_chars=1024,
        sleep=_apply_once,
        **options,
    )
    code = await code_ship.ship(run)
    out = capsys.readouterr().out
    return code, [json.loads(line) for line in out.splitlines() if line.startswith("{")]


async def _next_commit(w: Any) -> str:
    """The second commit, pushed and taken by the indexer's ingest pass."""
    from server.code.app.index import ingest_pass

    second = _commit(w.work, _SECOND, w.mirror)
    await asyncio.wait_for(ingest_pass.run_pass(w.indexer, w.ns), 120)
    assert await w.store.get_state(w.indexer, w.ns, "git_head") == second
    return second


async def _answers(w: Any, org: str) -> tuple[list[tuple], list[tuple]]:
    """What code.search and code.symbol answer in `org`'s entry."""
    from server.code.api.models_search import CodeSearchInput
    from server.code.api.models_symbol import CodeSymbolInput
    from server.code.app.search.handler import handle_code_search
    from server.code.app.symbol.symbol import handle_code_symbol

    found = await handle_code_search(
        CodeSearchInput(
            org=org,
            namespace=w.ns,
            query="ledger balance post amount",
            top_k=10,
            bodies="auto",
            legs="lexical",
            fresh=True,
            include_lessons=False,
            deadline_ms=0,
            rerank="none",
            embedding_model=w.embedder.model_name,
        )
    )
    symbol = await handle_code_symbol(
        CodeSymbolInput(
            org=org,
            namespace=w.ns,
            name="Ledger.post",
            include_lessons=False,
            include_history=False,
            include_examples=False,
        )
    )
    hits = sorted((u.unit_id, u.path, u.start_line, u.end_line, u.body) for u in found.results)
    defs = sorted(
        (u.path, u.start_line, u.end_line, u.signature, u.body) for u in symbol.definitions
    )
    return hits, defs


async def _same_answers(w: Any) -> None:
    ours = await _answers(w, w.indexer)
    assert ours[0] and ours[1]
    assert await _answers(w, w.serving) == ours


def _events(lines: list[dict], name: str) -> list[dict]:
    return [line for line in lines if line["event"] == name]


async def test_a_shipped_index_answers_as_the_indexers_and_a_next_commit_ships_as_a_delta(
    world: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    w = world
    code, lines = await _ship(w, capsys)
    assert code == 0, lines
    (cut,) = _events(lines, "cut")
    assert (cut["complete"], cut["commit_sha"], cut["paths"]) == (True, w.first, 3)
    assert _events(lines, "batch")[-1]["status"] == "applied"
    await _same_answers(w)

    second = await _next_commit(w)
    code, lines = await _ship(w, capsys)
    assert code == 0, lines
    (cut,) = _events(lines, "cut")
    assert (cut["complete"], cut["base_sha"], cut["commit_sha"]) == (False, w.first, second)
    assert cut["paths"] == 2  # src/ledger.py and src/audit.py
    assert _events(lines, "batch")[-1]["status"] == "applied"
    await _same_answers(w)

    # at the serving head with nothing listed: nothing is sent
    code, lines = await _ship(w, capsys)
    assert (code, [line["event"] for line in lines]) == (0, ["current"])


async def test_an_upload_cut_after_part_one_is_finished_by_the_next_run(
    world: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    w = world
    w.deployment.cut_from = 2
    code, lines = await _ship(w, capsys)
    (cut,) = _events(lines, "cut")
    assert code == 75 and cut["parts"] > 2
    assert w.deployment.sent == [0, 1]

    w.deployment.cut_from, w.deployment.sent = None, []
    code, lines = await _ship(w, capsys)
    assert code == 0, lines
    (resumed,) = _events(lines, "resumed")
    assert resumed["batch_id"] == cut["batch_id"] and not _events(lines, "cut")
    assert w.deployment.sent == list(range(2, cut["parts"]))
    assert _events(lines, "batch")[-1]["status"] == "applied"
    await _same_answers(w)


async def test_a_delta_refused_on_the_stamps_is_followed_by_a_complete_snapshot(
    world: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """The serving entry's rows are re-stamped after the sender read its status, as when
    another build's complete snapshot lands between: the apply refuses the delta, and the
    same run sends a complete snapshot."""
    w = world
    code, _ = await _ship(w, capsys)
    assert code == 0
    second = await _next_commit(w)

    async def restamp(body: dict[str, Any]) -> None:
        if body["seq"] == 0 and not body["header"]["complete"]:
            await w.store.set_state(w.serving, w.ns, "extractor_stamp", "0" * 16)

    w.deployment.before_part = restamp
    code, lines = await _ship(w, capsys)
    assert code == 0, lines
    delta, complete = _events(lines, "cut")
    assert (delta["complete"], complete["complete"]) == (False, True)
    assert complete["commit_sha"] == second and complete["paths"] == 4
    outcomes = [(b["batch_id"], b["status"]) for b in _events(lines, "batch")]
    assert (delta["batch_id"], "failed") in outcomes
    assert outcomes[-1] == (complete["batch_id"], "applied")
    failed = next(b for b in _events(lines, "batch") if b["status"] == "failed")
    assert "other extractor stamps" in failed["error"]
    await _same_answers(w)
