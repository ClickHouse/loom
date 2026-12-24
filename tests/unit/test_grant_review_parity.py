"""The source worker's grant review (`readers/grants.py`) is a port of the server's
read-only review (`server/tracker/app/onboarding.py`): the two hold one set of read
access types and one enabled-roles statement, as both modules' source spells them, and
refuse the same grants."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from server.tracker.app import onboarding as server

_ROOT = Path(__file__).resolve().parents[2]
_PAIRS = (("_READ_ACCESS", "READ_ACCESS"), ("_ENABLED_ROLES", "ENABLED_ROLES"))


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The worker's review: the worker package is not installed beside the server's unit
    tests, so it is imported from its directory, and needs the standard library alone."""
    monkeypatch.syspath_prepend(str(_ROOT / "source_worker"))
    return importlib.import_module("loom_source_worker.readers.grants")


def _assigned(path: Path, name: str) -> str:
    """The source of the value assigned to `name` at the top of the module at `path`."""
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            return ast.dump(node.value)
    raise AssertionError(f"{path} assigns no {name}")


@pytest.mark.parametrize(("ours", "theirs"), _PAIRS)
def test_the_worker_reads_the_servers_access_types_and_roles_statement(
    ours: str, theirs: str
) -> None:
    """Fails when the worker's read set or enabled-roles statement drifts from the
    server's, so a user one admits the other refuses."""
    assert _assigned(_ROOT / "server/tracker/app/onboarding.py", ours) == _assigned(
        _ROOT / "source_worker/loom_source_worker/readers/grants.py", theirs
    )


_CASES: list[tuple[list[str], list[dict[str, Any]]]] = [
    (["GRANT SELECT ON feed.documents TO reader"], []),
    (["GRANT SELECT(id, title), SHOW TABLES ON feed.* TO reader"], []),
    (["GRANT SELECT ON feed.documents TO reader", "REVOKE SELECT(body) ON feed.documents"], []),
    (["GRANT INSERT ON feed.documents TO reader"], []),
    (["GRANT ALTER UPDATE ON feed.* TO reader"], []),
    (["GRANT SELECT ON *.* TO reader WITH GRANT OPTION"], []),
    (["GRANT writers TO reader"], []),
    (["GRANT writers TO reader"], [{"role_name": "writers", "with_admin_option": 0}]),
    (["GRANT writers TO reader WITH ADMIN OPTION"], [{"role_name": "writers"}]),
    (["GRANT `odd, name` TO reader"], [{"role_name": "odd, name", "with_admin_option": 0}]),
    (["GRANT SELECT ON feed.t TO reader"], [{"role_name": "x", "with_admin_option": 1}]),
    (["GRANT REMOTE ON *.* TO reader"], []),
    (["CREATE USER reader"], []),
    (["GRANT SELECT ON `a ON b`.t TO reader"], []),
    (["GRANT dictGet ON feed.dict TO reader", ""], []),
]


@pytest.mark.parametrize(("lines", "enabled"), _CASES)
def test_the_worker_refuses_exactly_the_grants_the_server_refuses(
    worker: ModuleType, lines: list[str], enabled: list[dict[str, Any]]
) -> None:
    """Fails when a user the server's review finds read-only is refused by the worker's,
    or one the server refuses is admitted."""
    assert server.review_grants(lines, enabled).read_only == (
        worker.review_grants(lines, enabled) is None
    )
