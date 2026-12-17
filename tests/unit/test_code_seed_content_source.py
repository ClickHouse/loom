"""Where a base's content lives decides whether a branch may be built from it, and how
(`seed.base_refusal`, `seed.copy`).

A branch that reads through its store is built by copying its base's member rows; a branch
with content of its own, by copying the base's own chunk rows. A base is a base for a branch
only when it holds the content the branch's copy takes: a base with its own rows and no
member rows (an index the sweep moved out of the store, or built on its own) is no base for
a member that reads through the store, because the copy would take its manifest and no
binding of a chunk to it, and the branch would read ready with its chunks missing. A pinned
base that shares nothing (an outside grant reaches it) has no member rows to copy either.
"""

from __future__ import annotations

import contextlib
import importlib
from collections.abc import Iterator
from typing import Any

import pytest

from server.code.app.index import seed, store_publish
from server.code.domain.index import stores
from server.code.store.index import content_store
from server.core import leases
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio

ORG, STORE = "o", "crs-" + "c" * 24
MISMATCH = "its chunk content is not where this branch's is"


def _cfg(ns: str) -> Any:
    return repo_config(org=ORG, namespace=ns, path_prefixes=("src/",))


def _registry() -> None:
    def member(ns: str, *, store: str, pinned: int = 0) -> dict[str, Any]:
        return {
            "org": ORG,
            "namespace": ns,
            "row_kind": "member",
            "repository": STORE,
            "store": store,
            "pinned": pinned,
            "active": True,
        }

    stores.set_store_rows(
        [
            {"org": ORG, "namespace": STORE, "row_kind": "repository", "active": True},
            member("code-plain", store=STORE),
            member("code-plain-2", store=STORE),
            member("code-pinned", store="", pinned=1),
            member("code-pinned-2", store="", pinned=1),
            member("code-own", store=""),  # moved out of the store: its own rows, unpinned
            member("code-own-2", store=""),
        ]
    )


class _Repo:
    def __init__(self) -> None:
        self.state: dict[str, dict[str, Any]] = {}
        self.discarded: list[str] = []

    async def all_state(self, org: str, ns: str) -> dict[str, Any]:
        return {"git_head": {"value": "a" * 40, "detail": ""}}

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return "a" * 40 if key == "git_head" else ""

    async def seed_discard(self, org: str, ns: str) -> None:
        self.discarded.append(ns)


@pytest.fixture(autouse=True)
def _world(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    async def same_readers(base: Any, cfg: Any) -> str:
        return ""

    async def shares(org: str, ns: str) -> bool:
        return True

    monkeypatch.setattr(seed, "access_refusal", same_readers)
    previous = content_store.use_eligibility(shares)
    _registry()
    yield
    content_store.use_eligibility(previous)
    stores.reset_for_tests()


# --- the copy takes the content the base holds ------------------------------------------------


@pytest.mark.parametrize(
    ("target", "base", "taken"),
    [
        # a member that reads through its store: the base's member rows
        ("code-plain", "code-plain-2", True),
        ("code-plain", "code-pinned", True),
        ("code-plain", "code-own", False),
        # a branch with content of its own: the base's own rows
        ("code-pinned", "code-pinned-2", True),
        ("code-pinned", "code-own", True),
        ("code-own", "code-own-2", True),
        ("code-own", "code-pinned", True),
        ("code-own", "code-plain", False),
        ("code-pinned", "code-plain", False),
    ],
)
async def test_a_base_is_one_only_when_it_holds_the_content_the_copy_takes(
    target: str, base: str, taken: bool
) -> None:
    why = await seed.base_refusal(_Repo(), _cfg(base), _cfg(target))
    assert why == ("" if taken else MISMATCH)


# --- a pinned base that shares nothing is no base for a member --------------------------------


async def test_a_pinned_base_an_outside_grant_reaches_is_refused_not_waited_for() -> None:
    async def shares_nothing(org: str, ns: str) -> bool:
        return ns != "code-pinned"

    content_store.use_eligibility(shares_nothing)
    repo, base, target = _Repo(), _cfg("code-pinned"), _cfg("code-plain")
    why = await seed.base_refusal(repo, base, target, publication=True)
    assert why and why != seed.PUBLISHING
    assert why == await seed.base_refusal(repo, base, target)
    # a branch with content of its own copies the base's own rows, which it still has
    assert await seed.base_refusal(repo, base, _cfg("code-own")) == ""


# --- a copy that stops before its tables leaves nothing of an earlier try ---------------------


@pytest.fixture
def copy_world(monkeypatch: pytest.MonkeyPatch) -> None:
    entry_lock = importlib.import_module("server.code.app.index.entry_lock")
    erasing = importlib.import_module("server.code.app.index.erasing")

    @contextlib.asynccontextmanager
    async def no_lock(org: str, ns: str, *, wait: bool):
        yield None

    async def not_erasing(org: str, ns: str) -> bool:
        return False

    monkeypatch.setattr(entry_lock, "entry_lock", no_lock)
    monkeypatch.setattr(erasing, "being_erased", not_erasing)


@pytest.mark.parametrize(
    ("raised", "outcome"),
    [
        (leases.LeaseBusy("store"), "busy"),
        (store_publish.PublishIncompleteError("gaps"), "moved"),
    ],
)
async def test_a_publication_that_stops_the_copy_discards_what_an_earlier_try_copied(
    monkeypatch: pytest.MonkeyPatch,
    copy_world: None,
    seed_control: Any,
    raised: Exception,
    outcome: str,
) -> None:
    async def publish(org: str, ns: str, *a: Any, **kw: Any) -> Any:
        raise raised

    seed_control.seed(ORG, "code-plain", phase="copy")
    monkeypatch.setattr(store_publish, "publish", publish)
    repo = _Repo()
    assert await seed.copy(repo, _cfg("code-plain"), _cfg("code-pinned")) == outcome
    assert repo.discarded == ["code-plain"]
