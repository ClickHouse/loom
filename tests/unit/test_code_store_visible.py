"""A branch kept out of the shared store says so: `code.index_status` carries whether the
branch reads through the store and why not (`pinned`, `store_shared`, `store_reason`), and
`store_publish.publish` logs once per member when it skips an ineligible one
(server/code/domain/index/stores.py, server/code/app/index/store_publish.py)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from unittest.mock import AsyncMock

import pytest

from server.code.api.models_status import CodeIndexStatusOutput
from server.code.app.index import store_publish
from server.code.domain.index import repos, stores
from server.code.store.index import content_store

ORG = "acme"
TRUNK = "code-widgets"
BRANCH = "code-widgets-b1"
STORE = "crs-" + "b" * 24


def _rows(trunk_store: str = "", branch_store: str = "", branch_pinned: int = 0) -> list[dict]:
    return [
        {"org": ORG, "namespace": STORE, "row_kind": "repository", "store": STORE, "active": True},
        {
            "org": ORG,
            "namespace": TRUNK,
            "row_kind": "member",
            "repository": STORE,
            "store": trunk_store,
            "pinned": 1,
            "active": True,
        },
        {
            "org": ORG,
            "namespace": BRANCH,
            "row_kind": "member",
            "repository": STORE,
            "store": branch_store,
            "pinned": branch_pinned,
            "active": True,
        },
    ]


@pytest.fixture(autouse=True)
def _fresh() -> Iterator[None]:
    stores.reset_for_tests()
    repos.reset_for_tests()
    store_publish._skipped_said.clear()
    yield
    store_publish._skipped_said.clear()
    stores.reset_for_tests()
    repos.reset_for_tests()


def test_a_member_that_reads_through_the_store_is_shared() -> None:
    stores.set_store_rows(_rows(branch_store=STORE))
    assert stores.store_share(ORG, BRANCH, org_readable=True, join_policy="open") == (True, "")


def test_a_member_out_of_the_org_rule_says_which_policy_and_what_to_set() -> None:
    stores.set_store_rows(_rows())
    shared, reason = stores.store_share(ORG, BRANCH, org_readable=False, join_policy="approval")
    assert shared is False
    assert "join_policy approval" in reason
    assert "org-readable" in reason and "set join_policy open" in reason


def test_a_pinned_member_of_an_org_readable_index_publishes_so_it_is_shared() -> None:
    stores.set_store_rows(_rows())
    assert stores.store_share(ORG, TRUNK, org_readable=True)[0] is True


def test_an_org_readable_member_with_content_of_its_own_says_so() -> None:
    stores.set_store_rows(_rows())
    shared, reason = stores.store_share(ORG, BRANCH, org_readable=True, join_policy="open")
    assert shared is False and "content of its own" in reason


def test_a_namespace_no_store_holds_and_an_unread_registry_say_why() -> None:
    assert stores.store_share(ORG, TRUNK, org_readable=True) == (
        False,
        "the store registry is not read yet; ask again shortly",
    )
    stores.set_store_rows(_rows())
    shared, reason = stores.store_share(ORG, "elsewhere", org_readable=True)
    assert shared is False and reason.startswith("no store")


def test_the_status_model_carries_the_store_answer() -> None:
    assert {"pinned", "store_shared", "store_reason"} <= set(CodeIndexStatusOutput.model_fields)
    assert "own content" in (CodeIndexStatusOutput.model_fields["pinned"].description or "")


async def test_publish_logs_once_per_member_when_it_skips_an_ineligible_one(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stores.set_store_rows(_rows())
    content_store.use_eligibility(AsyncMock(return_value=False))
    caplog.set_level(logging.INFO, logger="loom.code_index.store_publish")
    for _ in range(3):
        assert (await store_publish.publish(ORG, TRUNK)).paths == 0
    lines = [r for r in caplog.records if "is not published into" in r.getMessage()]
    assert len(lines) == 1
    assert lines[0].levelno == logging.INFO and TRUNK in lines[0].getMessage()
