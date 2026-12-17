"""The rollback procedure of rolling-upgrades.md keeps self-service on: the registry
snapshot that `code.repo.remove` and the reads of a self-service branch go through is
empty while it is off, so turning it off in step (0) would break steps (2) and (3) and the
reads of every branch still shared."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.code.domain.index import repos
from server.core.errors import ValidationError
from server.settings import settings
from tests.unit.code_fixtures import repo_config

DOC = Path(__file__).resolve().parents[2] / "docs/architecture/rolling-upgrades.md"


def _procedure() -> str:
    text = DOC.read_text(encoding="utf-8")
    start = text.index("**Rollback procedure.**")
    return text[start : text.index("\n## ", start)]


@pytest.fixture
def _registry_branch() -> object:
    cfg = repo_config(org="o", namespace="code-b", repo="o/r", source="registry")
    repos.set_registry_repos([cfg], frozenset({("o", "code-b")}))
    yield cfg
    repos.reset_for_tests()


def test_a_registry_branch_is_unknown_to_every_reader_while_self_service_is_off(
    monkeypatch: pytest.MonkeyPatch, _registry_branch: object
) -> None:
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    assert repos.repo_for_namespace("o", "code-b") is _registry_branch
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    assert repos.repo_for_namespace("o", "code-b") is None


@pytest.mark.asyncio
async def test_removing_a_registry_branch_is_refused_while_self_service_is_off(
    monkeypatch: pytest.MonkeyPatch, _registry_branch: object
) -> None:
    from unittest.mock import AsyncMock

    from server.code.api.models_repos import CodeRepoRemoveInput
    from server.code.app import repo_admin

    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    monkeypatch.setattr(repo_admin, "_require_same_org", lambda org: None)
    monkeypatch.setattr(repo_admin.reg, "refresh_db_repos", AsyncMock())
    with pytest.raises(ValidationError, match="is not a repository index"):
        await repo_admin.handle_code_repo_remove(
            CodeRepoRemoveInput(org="o", namespace="code-b", confirm="code-b")
        )


def test_the_procedure_never_turns_self_service_off() -> None:
    procedure = " ".join(_procedure().split())
    assert "`code_self_service_enabled` off" not in procedure
    assert "keep `code_self_service_enabled` on" in procedure.lower()


def test_the_freeze_stops_every_call_that_makes_a_plain_member() -> None:
    """`code.repo.add` of a branch of an indexed repository, alone or with `branches`, joins
    its repository's store as a shared-only member, as `code.repo.add_branch` does."""
    import re

    procedure = " ".join(_procedure().split())
    step_0 = procedure[procedure.index("(0)") : procedure.index("(1)")]
    assert "`code.repo.add_branch`" in step_0 and "`code.repo.pin` with `pinned: false`" in step_0
    assert re.search(r"`code\.repo\.add`[^`]*`branches`", step_0), step_0
    assert "both stay off" not in procedure
