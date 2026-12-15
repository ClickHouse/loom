"""An unread share rule is not the rule answering no.

`repo_admin._shares_store` decides whether a new member row names its store. The rule
answers `False` for a branch that may not share (restricted, not open, a grant from
outside the org rule) and that is a decision. A *read* that fails — ClickHouse
unreachable or the pool unconnected, a grant row that will not decode — was answered the
same way with nothing recorded, so an add wrote a member whose store is `''`, and nothing
rewrites that column: the repository could never share content, and no log said so.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app import repo_admin
from server.code.app.index.store_control.keeper import snapshot
from server.code.domain.index import repos, stores
from server.code.store.index import CodeRepo, content_store
from server.core.errors import BackendUnavailableError
from server.identity.app import org_rule_readers
from server.identity.store import grants as grants_repo
from tests.unit.store_keys_fake import StoreKeysFake

ORG = "acme"
TRUNK = "code-widgets"


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    repos.reset_for_tests()
    stores.set_store_rows([])
    previous = content_store.use_eligibility(None)
    yield
    repos.reset_for_tests()
    stores.set_store_rows([])
    content_store.use_eligibility(previous)


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> StoreKeysFake:
    keys = StoreKeysFake().install(monkeypatch)
    monkeypatch.setattr(repo_admin.reg, "read_stores", AsyncMock())
    monkeypatch.setattr(snapshot, "read_stores", AsyncMock())
    # The member rows a failed creation drops are a durable read this suite's doubles do not
    # answer, and not what it tests.
    monkeypatch.setattr(CodeRepo, "drop_member_rows", AsyncMock())
    return keys


async def _create(classification: str = "standard", policy: str = "open") -> str:
    return await repo_admin._create_store(
        org=ORG,
        namespace=TRUNK,
        repo="acme/widgets",
        git_remote="https://github.com/acme/widgets.git",
        branch="main",
        classification=classification,
        join_policy=policy,
        path_prefixes=[],
        exclude=[],
        exclude_generated=True,
    )


async def test_an_unread_share_rule_takes_the_add_down_with_the_store(
    written: StoreKeysFake,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The grant read failed: the add stops before it writes anything, rather than a
    member written with no store. A repository whose every row is its own and whose `crs-`
    store is empty is what the other answer costs."""

    async def _unreadable(*_a: Any, **_k: Any) -> list[Any]:
        raise RuntimeError("ClickHouse client not connected; call connect() first")

    monkeypatch.setattr(grants_repo, "people_page", _unreadable)
    with caplog.at_level(logging.WARNING, logger="server.code.app.repo_admin"):
        with pytest.raises(BackendUnavailableError):
            await _create()
    assert written.writes == [], (
        "the rule is read before the store's first row, so nothing is undone"
    )
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    text = warning.getMessage()
    assert ORG in text and TRUNK in text and "RuntimeError" in text


async def test_a_branch_add_stops_before_its_member_row_is_written(
    written: StoreKeysFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`code.repo.add_branch` asks the same rule before its member row: an unread rule
    stops it there, with nothing written to take back."""

    async def _unreadable(*_a: Any, **_k: Any) -> list[Any]:
        raise RuntimeError("ClickHouse client not connected; call connect() first")

    monkeypatch.setattr(grants_repo, "people_page", _unreadable)
    with pytest.raises(BackendUnavailableError):
        await repo_admin._shares_store(ORG, "code-widgets-26", "standard", "open")
    assert written.writes == []


@pytest.mark.parametrize(
    ("classification", "policy"),
    [("standard", "approval"), ("standard", "closed"), ("restricted", "approval")],
)
async def test_a_benign_no_is_still_a_member_with_content_of_its_own(
    written: StoreKeysFake,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    classification: str,
    policy: str,
) -> None:
    """The fallback the silence was for: a branch the rule answers no to keeps content of
    its own, and that is a decision, so nothing is warned about."""

    async def _no_outside_grant(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(org_rule_readers, "outside_grant", _no_outside_grant)
    with caplog.at_level(logging.WARNING, logger="server.code.app.repo_admin"):
        await _create(classification, policy)
    member = written.by_namespace()[TRUNK]
    assert member["store"] == ""
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_the_sweep_records_an_unread_rule_and_still_fails_closed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The sweep keeps answering no — moving a member out is reversible and sharing
    content on a condition it could not read is not — but it no longer answers silently."""

    async def _unreadable(*_a: Any, **_k: Any) -> bool:
        raise RuntimeError("ClickHouse client not connected; call connect() first")

    monkeypatch.setattr(org_rule_readers, "admits_only_org_rule", _unreadable)
    with caplog.at_level(logging.WARNING, logger="server.identity.app.org_rule_readers"):
        assert await org_rule_readers.only_org_rule_readers(ORG, TRUNK) is False
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    text = warning.getMessage()
    assert ORG in text and TRUNK in text and "RuntimeError" in text
