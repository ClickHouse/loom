"""The catalogue cards of composite reads (`composites.CompositeCards`): a card for each
approved version in a namespace its reader reads, an index line for each once every
replica knows the card type, the card's address, and the card as `knowledge.get` renders
it."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import reach as auth_reach
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import BackendUnavailableError
from server.knowledge.app import catalog_fetch
from server.knowledge.app import composites as h
from server.knowledge.domain import catalog_card
from server.knowledge.domain import composites as dom
from server.knowledge.store import composites as store
from server.operations.base import Role
from server.settings import settings
from tests.fixtures.composite_decl import composite_decl

ORG = "acme"


def _row(namespace: str, name: str, state: store.State, **changes: Any) -> store.CompositeRow:
    raw = {**composite_decl(), "name": name, **changes}
    decl = dom.parse(raw, max_parts=16)
    return store.CompositeRow(
        org=ORG,
        namespace=namespace,
        name=name,
        digest=dom.digest(decl),
        description=decl.description,
        declaration=dom.declaration_json(decl),
        state=state,
        set_at=naive_utc_now_ms(),
        approved_at=naive_utc_now_ms() if state == "approved" else None,
        version=1,
    )


ROWS = [
    _row("eng", "blocker_fixes", "approved"),
    _row("eng", "pending_one", "pending"),
    _row("ops", "runbooks", "approved"),
    _row("eng", "linted", "approved", description="Issues found with live.query over the board."),
]


@pytest.fixture
def reach(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The approved rows `ROWS` holds, and a reader who reads `eng` alone (`ops` answers
    an unverifiable grant)."""

    async def serving(
        org: str, namespaces: Sequence[str], *, names: Sequence[str] = (), cap: int
    ) -> list[store.CompositeRow]:
        return [
            r
            for r in ROWS
            if r.namespace in namespaces
            and r.state == "approved"
            and (not names or r.name in names)
        ]

    monkeypatch.setattr(store, "serving", serving)
    row_reach = AsyncMock(side_effect=lambda org, ns, role: True if ns == "eng" else None)
    monkeypatch.setattr(h.authz, "row_reach", row_reach)
    return row_reach


async def test_cards_are_the_approved_composites_the_reader_reads(reach: AsyncMock) -> None:
    cards = await h.CompositeCards().cards(ORG, ["eng", "ops"])
    assert [(c.namespace, c.name, c.type, c.kind) for c in cards] == [
        ("eng", "blocker_fixes", "composite", "composite"),
        ("eng", "linted", "composite", "composite"),
    ]
    assert sorted(c.args[1:] for c in reach.await_args_list) == [
        ("eng", Role.VIEWER),
        ("ops", Role.VIEWER),
    ]
    card = cards[0]
    assert card.composite is not None
    assert card.composite.example == {
        "op": "eng/composite/blocker_fixes",
        "params": {"topic": "<topic>"},
    }
    assert card.composite.params["required"] == ["topic"]
    assert card.composite.parts[0] == {"id": "blockers", "kind": "search"}
    assert card.description is not None and card.description.startswith("Blocker issues")
    # A description a refusing finding holds now is not served.
    assert cards[1].description is None
    # The names reach the store's read, which takes no other row.
    named = await h.CompositeCards().cards(ORG, ["eng"], names=["linted"])
    assert [c.name for c in named] == ["linted"]
    two = await h.CompositeCards().cards(ORG, ["eng"], names=["linted", "blocker_fixes", "gone"])
    assert sorted(c.name for c in two) == ["blocker_fixes", "linted"]


async def test_an_unreadable_namespace_gives_no_card(reach: AsyncMock) -> None:
    reach.side_effect = lambda org, ns, role: None
    assert await h.CompositeCards().cards(ORG, ["eng", "ops"]) == []


async def test_index_lines_wait_for_every_replica(
    reach: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet = AsyncMock(return_value=False)
    monkeypatch.setattr(h.instances, "fleet_state_cached", fleet)
    assert await h.CompositeCards().index_lines(ORG, "eng") == []
    fleet.assert_awaited_once_with(h.COMPOSITES_MIGRATION)

    fleet.return_value = None
    with pytest.raises(BackendUnavailableError):
        await h.CompositeCards().index_lines(ORG, "eng")

    fleet.return_value = True
    lines = await h.CompositeCards().index_lines(ORG, "eng")
    assert [(ln.card_type, ln.card_key, ln.name) for ln in lines] == [
        ("composite", "blocker_fixes", "blocker_fixes"),
        ("composite", "linted", "linted"),
    ]
    assert lines[0].line.startswith("blocker_fixes · composite read · parameters topic — Blocker")
    assert all(len(ln.line) <= catalog_card.INDEX_LINE_MAX for ln in lines)
    assert lines[1].line == "linted · composite read · parameters topic"


def test_a_composite_card_has_an_address_of_its_type() -> None:
    uri = catalog_card.card_uri("eng", "blocker_fixes", "composite")
    assert uri == "catalog://eng/composite/blocker_fixes"
    assert catalog_card.parse_card_uri(uri) == ("eng", "blocker_fixes", "composite")


@pytest.mark.parametrize("sent", ["group:g", ""])
async def test_the_rendered_card_shows_the_parameters_parts_and_call(
    reach: AsyncMock, sent: str
) -> None:
    """Fails when the card's `live.query` call drops the audience its read named, so
    following it reads for the caller alone, or names one the read did not."""
    [card, _] = await h.CompositeCards().cards(ORG, ["eng"])
    with auth_reach.bound(auth_reach.Reach(org=ORG, audience=auth_reach.parse_audience(sent))):
        text = catalog_fetch.render_card(card)
    assert "| `topic` | string | yes |  | Words the blocker issues contain. |" in text
    assert "## Parts\n- `blockers`: search\n- `branches`: query" in text
    audience = f'"audience": "{sent}", ' if sent else ""
    assert (
        f'- `live.query` with `{{{audience}"calls": [{{"id": "1", '
        '"op": "eng/composite/blocker_fixes", "params": {"topic": "<topic>"}}]}`'
    ) in text


async def test_a_parameters_text_a_refusing_finding_holds_is_left_off_the_card(
    reach: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parameter's description and default leave the card, its call and its rendering
    while a refusing finding holds on them now, as the description does."""
    params = [
        *composite_decl()["params"],
        {"name": "board", "type": "string", "default": "triage", "description": "The board."},
    ]
    row = _row("eng", "boards", "approved", params=params)
    monkeypatch.setattr(store, "serving", AsyncMock(return_value=[row]))
    monkeypatch.setattr(settings, "catalog_lint_agent_phrases", "the board,triage")
    [card] = await h.CompositeCards().cards(ORG, ["eng"])
    assert card.composite is not None
    assert card.composite.params["properties"]["board"] == {
        "type": "string",
        "maxLength": dom.STRING_PARAM_MAX,
    }
    assert card.composite.example["params"] == {"topic": "<topic>", "board": "<board>"}
    assert card.description == row.description
    text = catalog_fetch.render_card(card)
    assert "| `board` | string | no |  |  |" in text
    assert "triage" not in text and "The board." not in text
