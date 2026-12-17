"""A store revived for a branch added again is given back as it was when the add fails.

The tombstone of a repository whose last member left keeps its name, `repo_key`, remote and
`id_seed`: the retry of a failed add finds the store by that key and takes the same name and
seed. The undo of a failed creation therefore writes the revived row inactive, mirroring
every column, not a bare inactive row that would hide the store from the retry."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app import repo_admin
from server.code.app.index import repo_registry as reg
from server.code.app.index.store_control.keeper import lifecycle, snapshot
from server.code.domain.index import stores
from server.code.domain.index.remote import repo_key
from server.code.store.index import CodeRepo
from server.core.errors import BackendUnavailableError
from server.identity.app import org_rule_readers
from tests.unit.store_keys_fake import StoreKeysFake

ORG, TRUNK = "acme", "code-widgets-main"
STORE = "crs-" + "a" * 24
REMOTE = "https://github.com/acme/widgets.git"


def _tombstone() -> dict[str, Any]:
    """What `forget` leaves of a repository whose last member left."""
    return {
        "org": ORG,
        "namespace": STORE,
        "row_kind": stores.REPOSITORY_ROW,
        "store": STORE,
        "repository": "",
        "repo_key": repo_key("acme/widgets", REMOTE),
        "git_remote": REMOTE,
        "trunk_namespace": "",
        "id_seed": "seed-of-the-first-index",
        "active": False,
        "version": 5,
    }


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> StoreKeysFake:
    keys = StoreKeysFake().install(monkeypatch)
    keys.seed([_tombstone()])
    monkeypatch.setattr(reg, "read_stores", AsyncMock())
    monkeypatch.setattr(snapshot, "read_stores", AsyncMock())
    monkeypatch.setattr(lifecycle, "fleet", SimpleNamespace(require_fleet_reads_stores=AsyncMock()))
    return keys


async def _create() -> str:
    return await repo_admin._create_store(
        org=ORG,
        namespace=TRUNK,
        repo="acme/widgets",
        git_remote=REMOTE,
        branch="main",
        classification="standard",
        join_policy="open",
        path_prefixes=[],
        exclude=[],
        exclude_generated=True,
    )


async def test_a_revived_store_whose_add_fails_goes_back_with_its_key_and_seed(
    sent: StoreKeysFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(org_rule_readers, "admits_only_org_rule", AsyncMock(return_value=True))
    monkeypatch.setattr(CodeRepo, "drop_member_rows", AsyncMock(side_effect=RuntimeError("down")))
    with pytest.raises(RuntimeError, match="down"):
        await _create()
    assert [rev for _key, rev, _body in sent.writes] == [6, 7], "the revival, then the undo"
    revived, undone = sent.writes[0][2], sent.writes[1][2]
    assert revived["repository"]["active"] is True
    assert revived["repository"]["id_seed"] == "seed-of-the-first-index"
    assert revived["members"][TRUNK]["active"] is True
    head, member = undone["repository"], undone["members"][TRUNK]
    assert head["namespace"] == STORE and head["active"] is False and member["active"] is False
    assert head["repo_key"] == _tombstone()["repo_key"], "the retry finds the store by its key"
    assert head["git_remote"] == REMOTE
    assert head["id_seed"] == "seed-of-the-first-index", "its chunk ids stay the same"


async def test_a_share_rule_that_cannot_be_read_writes_nothing(
    sent: StoreKeysFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read is retried for free: it comes before the first write, so a failure leaves no
    revived row to undo."""
    monkeypatch.setattr(
        org_rule_readers, "admits_only_org_rule", AsyncMock(side_effect=OSError("grants down"))
    )
    monkeypatch.setattr(CodeRepo, "drop_member_rows", AsyncMock())
    with pytest.raises(BackendUnavailableError):
        await _create()
    assert sent.writes == []
