"""A git working tree indexed commit by commit, for in-process tests of what reads the
code index: `Repo` makes commits, `index_commit` does for one commit what the ingest
worker does, and `registry_snapshot` keeps the repositories the tests configured.
`registered` registers one repository with document anchors on, and the `Registered`
it yields indexes its commits and writes the documents that cover its code. A test that
asks for `unindexed` reads a registry that lists no repository."""

from __future__ import annotations

import contextlib
import dataclasses
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest


class Repo:
    """A git working tree whose `.git` is the mirror the index reads."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True)
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.email", "it@example.com")
        self._git("config", "user.name", "it")

    def _git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.root, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, files: dict[str, str | None], *, mv: tuple[str, str] | None = None) -> str:
        if mv:
            (self.root / mv[1]).parent.mkdir(parents=True, exist_ok=True)
            self._git("mv", *mv)
        for path, text in files.items():
            p = self.root / path
            if text is None:
                self._git("rm", "-q", path)
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
            self._git("add", path)
        self._git("commit", "-q", "-m", "change")
        return self._git("rev-parse", "HEAD")

    def file_at(self, sha: str, path: str) -> bytes | None:
        """`path` as commit `sha` holds it; None when it holds no such file."""
        done = subprocess.run(["git", "show", f"{sha}:{path}"], cwd=self.root, capture_output=True)
        return done.stdout if done.returncode == 0 else None


async def index_commit(org: str, ns: str, repo: Repo, sha: str, paths: list[str]) -> None:
    """What the ingest worker does for one commit: re-ingest the changed paths as the
    commit holds them (a path it no longer holds is tombstoned) and advance the namespace's
    head. A commit behind the working tree is indexed as it was."""
    from server.code.app.index.ingest import ingest_file, tombstone_file
    from server.code.store.index import CodeRepo
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    code = CodeRepo()
    for path in paths:
        source = repo.file_at(sha, path)
        if source is not None:
            await ingest_file(
                code,
                org,
                ns,
                path=path,
                source=source,
                commit_sha=sha,
                embedding_model="fake-ngram-1024",
                embedder=FakeNGramEmbedder(dim=settings.embedding_dim),
            )
        else:
            await tombstone_file(code, org, ns, path=path, embedding_model="fake-ngram-1024")
    await code.set_state(org, ns, "git_head", sha)


async def registry_snapshot(**_: Any) -> list[Any]:
    """A stand-in for `repo_registry.refresh_db_repos`: the registry as the tests configured
    it. A timed read of loom.code_repos, which holds none of their entries, would replace
    them; a mentor warm-up's listing gate makes one, between tests too."""
    from server.code.domain.index.repos import registry_repos

    return registry_repos()


@pytest.fixture
def unindexed() -> Iterator[None]:
    """A registry read that lists no repository, before the test and after it: a pull
    request's repository is then one Loom does not index, so its block reads the runs that
    linked themselves to it."""
    from server.code.domain.index.repos import set_registry_repos

    set_registry_repos([], frozenset())
    yield
    set_registry_repos([], frozenset())


@contextlib.contextmanager
def acting(org: str, *namespaces: str, subject: str) -> Iterator[None]:
    """In-process calls in this block act as `subject`'s writer token in `org` on
    `namespaces`."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject=subject,
            org=org,
            namespaces=namespaces,
            roles=(Role.WRITER,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


@dataclasses.dataclass
class Registered:
    """A repository registered in `org`: its working tree `git`, its trunk code namespace
    `trunk`, its id `rid` and the commit last indexed, `head`."""

    org: str
    git: Repo
    trunk: str
    rid: str
    head: str = ""

    async def commit(self, files: dict[str, str | None]) -> str:
        """Commit `files` and index the commit at the trunk."""
        self.head = self.git.commit(files)
        await index_commit(self.org, self.trunk, self.git, self.head, list(files))
        return self.head

    async def write(self, namespace: str, uri: str, text: str, **fields: Any) -> None:
        """`knowledge.upsert` of `text` at `uri` in `namespace`, tagged with the repository,
        by an author who reads `namespace` and the trunk, so its anchors resolve on the
        repository; a repository's own document when `namespace` is the trunk."""
        from server.code.domain.index.repo_documents import KIND_TAG
        from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
        from server.knowledge.app.writes import handle_knowledge_upsert

        own = namespace == self.trunk
        tags = [KIND_TAG, f"repo:{self.rid}"] if own else [f"repo:{self.rid}"]
        route: dict[str, Any] = {"review_route": "internal:repo-documents"} if own else {}
        with acting(self.org, namespace, self.trunk, subject="author@example.com"):
            await handle_knowledge_upsert(
                KnowledgeUpsertInput(
                    org=self.org,
                    namespace=namespace,
                    source_uri=uri,
                    content=text,
                    tags=tags,
                    **fields,
                ),
                **route,
            )


@contextlib.contextmanager
def registered(
    org: str, name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Registered]:
    """acme/<name> registered in `org` at its trunk `code-<name>`, its working tree under
    `tmp_path`, with self-service repositories and document anchors on, until the block
    ends. Skips without git."""
    from server.code.app.index import repo_registry
    from server.code.domain.index.remote import repo_tag
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.memory.app import for_file
    from server.settings import settings

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    remote = f"https://github.com/acme/{name}.git"
    git = Repo(tmp_path / name)
    cfg = RepoConfig(
        org=org,
        namespace=f"code-{name}",
        repo=f"acme/{name}",
        git_dir=str(git.root / ".git"),
        git_remote=remote,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([cfg], frozenset())
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_doc_anchors_enabled", True)
    # A documents read of `memory.for_file` is not cut by its wall-clock bound: the cases
    # assert what it serves, and tests/unit/test_memory_for_file_documents.py covers the
    # bound.
    monkeypatch.setattr(for_file, "_DOCUMENTS_SECONDS", 30.0)
    monkeypatch.setattr(repo_registry, "refresh_db_repos", registry_snapshot)
    monkeypatch.setattr(repo_registry, "registry_read", lambda: True)
    try:
        yield Registered(org, git, cfg.namespace, repo_tag(remote).removeprefix("repo:"))
    finally:
        set_registry_repos([], frozenset())
