"""What a move checks of the source cell's configuration (server/cli/cell_move.py): a
configured org of the first cell never moves, one of a later cell moves once the later
cell's configuration drops it, and each end-user issuer the source trusts for the org must
be this cell's too, since its tokens go by their `org` claim to the org's cell."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.cli import cell_move
from server.core import cell
from server.settings import settings
from server.settings.catalog import EndUserIssuer

KEYS = "https://idp.example.test/jwks"


class _Directory:
    def __init__(self, row: dict[str, Any]) -> None:
        self.row = row
        self.read: list[str] = []

    async def cell(self, name: str) -> dict[str, Any]:
        self.read.append(name)
        return self.row


def _fp(*orgs: str) -> dict[str, Any]:
    return cell.as_value({**cell.DEFAULTS, "configured_orgs": list(orgs)})


async def test_an_org_the_source_does_not_configure_needs_no_step() -> None:
    directory = _Directory({"is_first": True, "current_fp": _fp("other"), "next_fp": None})
    assert await cell_move.configured_step(directory, "eu-1", "x") == ""  # type: ignore[arg-type]
    assert directory.read == ["eu-1"]


async def test_the_first_cell_keeps_its_configured_orgs() -> None:
    directory = _Directory({"is_first": True, "current_fp": _fp("x"), "next_fp": None})
    with pytest.raises(cell_move.Refused, match="configured org of the first cell"):
        await cell_move.configured_step(directory, "eu-1", "x")  # type: ignore[arg-type]


@pytest.mark.parametrize("pair", [(_fp("x"), None), (_fp(), _fp("x")), (_fp("x"), _fp())])
async def test_a_later_cells_configured_org_moves_once_both_values_drop_it(pair: Any) -> None:
    """Listed in the current or the pending value: the step names the update apply waits
    for, so `plan` and `precopy` go on and the drain, the seal and the flip refuse."""
    current, pending = pair
    row = {"is_first": False, "current_fp": current, "next_fp": pending}
    step = await cell_move.configured_step(_Directory(row), "eu-1", "x")  # type: ignore[arg-type]
    assert "`loom cell update --cell eu-1 --config`" in step and "`--finish`" in step


async def test_the_routers_refusal_of_the_cells_read_is_a_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A definite refusal (a wrong `--source-env` cell, a router replica not upgraded) exits
    as a refusal; a lost reply stays an unknown outcome, which the same command reruns."""
    from server.cli import cell_control
    from server.core.cell_ch import Refusal

    answer: list[Exception] = []

    async def request(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise answer[0]

    monkeypatch.setattr(cell_control, "request", request)
    directory = cell_move.Directory(httpx.URL("http://router.example.test"))
    said = "router refused the read (404 NO_SUCH_CELL): cell 'eu-9' is not in the directory"
    answer.append(cell_control.RouterRefused([Refusal("cell control", said)]))
    with pytest.raises(cell_move.Refused) as refused:
        await directory.cell("eu-9")
    assert str(refused.value) == f"cell control: {said}"
    answer[0] = cell_control.refused("router reply unknown (ReadTimeout): stop and rerun")
    with pytest.raises(cell_control.Refused) as raised:
        await directory.cell("eu-9")
    assert not isinstance(raised.value, cell_move.Refused)


def _issuers(**specs: dict[str, Any]) -> dict[str, EndUserIssuer]:
    return {iss: EndUserIssuer.parse(iss, spec) for iss, spec in specs.items()}


@pytest.mark.parametrize(
    "ours,why",
    [
        ({}, "lacks"),
        ({"https://shop": {"orgs": ["shop-*"], "jwks_url": "https://other/jwks"}}, "lacks"),
        ({"https://shop": {"orgs": ["store-*"], "jwks_url": KEYS}}, "matches no such org"),
        ({"https://shop": {"orgs": ["store-*", "shop-x"], "jwks_url": KEYS}}, ""),
        ({"https://shop": {"orgs": ["shop-*"], "jwks_url": KEYS}}, ""),
    ],
)
def test_each_end_user_issuer_of_the_org_must_be_this_cells_too(
    monkeypatch: pytest.MonkeyPatch, ours: dict[str, Any], why: str
) -> None:
    monkeypatch.setattr(settings, "jwt_end_user_issuers_json", json.dumps(ours) if ours else "")
    source = SimpleNamespace(
        end_user_issuers=lambda: _issuers(
            **{
                "https://shop": {"orgs": ["shop-*"], "jwks_url": KEYS},
                "https://other": {"orgs": ["acme"], "jwks_url": KEYS},
            }
        )
    )
    reason = cell_move.issuer_refusal(source, "shop-x")  # type: ignore[arg-type]
    assert (why in reason) if why else reason == ""
    # An issuer that signs for none of the org's names is not this move's to judge.
    assert cell_move.issuer_refusal(source, "acme-2") == ""  # type: ignore[arg-type]
