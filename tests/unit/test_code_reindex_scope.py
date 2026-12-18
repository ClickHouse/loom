"""code.reindex moves the ingest watermark of a namespace a repository entry indexes, and
of no other: no ingest walks a namespace without an entry, so it answers as not
configured (404), as code.refresh does."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.api.models_ingest import CodeReindexInput
from server.code.app import admin
from server.core.errors import NotFoundError
from server.settings import settings
from tests.unit.code_fixtures import repo_config
from tests.unit.head_rows import head_rows

HEAD, BEFORE = "a" * 40, "b" * 40


class _Repo:
    def __init__(self) -> None:
        self.written: list[tuple[str, str, str, str]] = []

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return BEFORE

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.written.append((org, ns, key, value))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Repo:
    """o/code-a, the scalar entry (`LOOM_CODE_*`), is the one configured entry."""
    from server.code.domain.index import repos

    out = _Repo()
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_org", "o")
    monkeypatch.setattr(settings, "code_namespace", "code-a")
    monkeypatch.setattr(repos, "configured_repos", lambda: [repo_config(namespace="code-a")])
    monkeypatch.setattr(admin, "CodeRepo", lambda: out)
    return out


@pytest.mark.parametrize(
    ("org", "ns"), [("other-org", "code-a"), ("o", "code-b")], ids=["other_org", "same_org"]
)
def test_a_namespace_no_entry_indexes_is_refused_and_nothing_is_written(
    store: _Repo, org: str, ns: str
) -> None:
    with pytest.raises(NotFoundError, match=f"{org}/{ns} has no repository entry, so no ingest"):
        asyncio.run(
            admin.handle_code_reindex(CodeReindexInput(org=org, namespace=ns, git_head=HEAD))
        )
    assert store.written == []


@pytest.mark.seeding_read
def test_a_watermark_move_during_a_seed_is_refused(
    store: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review round's manual watermark: the branch sat in HEAL with no watermark and code.reindex
    moved the head — `seeding` flipped true→false while the phase still held copied
    rows. The move is a publication: it waits for the seed like every other read, and
    it writes nothing."""
    from server.code.app.index import seed_state
    from server.code.store import index as store_mod
    from server.core.control_state import Versioned
    from server.core.errors import BackendUnavailableError

    async def read_many(pairs: list[tuple[str, str]]) -> list[Versioned]:
        return [
            Versioned(seed_state.key_for(o, n), 3, "e1", "", {"phase": "heal"}) for o, n in pairs
        ]

    class _State:
        async def state_rows_for_keys(
            self, keys: list[str], pairs: list[tuple[str, str]] | None = None
        ) -> tuple[dict[str, dict[tuple[str, str], Any]], int]:
            return head_rows({}, keys)  # no watermark: the HEAL holds rows back

    monkeypatch.setattr(seed_state, "read_many", read_many)
    monkeypatch.setattr(store_mod, "CodeRepo", lambda: _State())
    with pytest.raises(BackendUnavailableError, match="code-a"):
        asyncio.run(
            admin.handle_code_reindex(CodeReindexInput(org="o", namespace="code-a", git_head=HEAD))
        )
    assert store.written == [], "the watermark of a seeding branch is not the operator's to move"


def test_the_entrys_namespace_moves_its_watermark(store: _Repo) -> None:
    out = asyncio.run(
        admin.handle_code_reindex(CodeReindexInput(org="o", namespace="code-a", git_head=HEAD))
    )
    assert (out.previous_head, out.new_head) == (BEFORE, HEAD)
    assert store.written == [("o", "code-a", "git_head", HEAD)]
