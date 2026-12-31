"""memory.move_to_team copies a private note into its team as a fresh row that would keep
the note's label columns. The team's reads check no label set and test a removal only
against the team's summary, which lists none of the note's, so a labelled note is refused
with 422 before the team is read or anything is written: one stored in the home, and one
stored in the home's derived shadow that the caller is served. A removal of the team itself
is refused too: the team's row would carry it, and the team would refuse a snapshot and an
export. A shadow note the caller is not served answers as missing, as its read does.

The handler runs over stubbed reads of the home, its shadow and the team; each test fails
when the move answers otherwise or reaches a read or write the case rules out."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.errors import KeyTakenError, LabelledCopyRefusedError, NotFoundError
from server.memory.api.models_private import MemoryMoveToTeamInput
from server.memory.app import move_to_team, private_notes
from server.memory.app.private_notes import PrivateReach
from server.memory.store import MemoryRow, reads

_TO = PrivateReach(home="home-alice", team="team", person="alice", org="o")
_SHADOW = naming.shadow_of(_TO.home)
_MID = "11111111-1111-1111-1111-111111111111"


def _note(**over: Any) -> MemoryRow:
    fields: dict[str, Any] = {
        "memory_id": _MID,
        "org": "o",
        "namespace": _TO.home,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "deploys",
        "memory_type": "semantic",
        "value": "Deploys freeze on Fridays.",
        "confidence": 1.0,
        "version": 1,
        "pinned": False,
        "created_at": datetime(2026, 9, 12, tzinfo=UTC),
        "expires_at": None,
    }
    return MemoryRow(**{**fields, **over})


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A home whose notes under the key are `state.notes`, by the namespace each is stored
    in, a caller served the label sets in `state.served`, and the steps the move reached in
    `state.reached`: the team's heads read and the row it would move."""
    state = SimpleNamespace(notes={}, served=(), reached=[])

    async def reach(org: str, team: str, **_: Any) -> PrivateReach:
        return _TO

    async def authorized(*_: Any, **__: Any) -> None:
        return None

    async def heads(
        org: str, namespace: str, keys: Any, *, team: str = "", dead: bool = False
    ) -> list[dict[str, Any]]:
        note = state.notes.get(namespace)
        return [] if dead or note is None else [{"memory_id": str(note.memory_id)}]

    async def by_ids(org: str, namespace: str, ids: list[str], **_: Any) -> dict[str, Any]:
        note = state.notes.get(namespace)
        return {} if note is None else {str(note.memory_id): note}

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, shadows={_SHADOW: state.served})

    async def team_heads(*_: Any, **__: Any) -> dict[Any, Any]:
        state.reached.append("team heads")
        return {}

    async def team_holds(*_: Any, **__: Any) -> None:
        return None

    async def moved(note: MemoryRow, row: dict[str, Any], head: Any) -> str:
        state.reached.append(row)
        return "moved"

    monkeypatch.setattr(move_to_team.private_notes, "reach", reach)
    monkeypatch.setattr(move_to_team, "check_authorized", authorized)
    monkeypatch.setattr(move_to_team.private_notes, "heads", heads)
    monkeypatch.setattr(move_to_team.memory_repo, "heads_by_ids_for_write", by_ids)
    monkeypatch.setattr(label_scope, "_loader", scope)
    monkeypatch.setattr(move_to_team.memory_repo, "memory_rows_by_identity_keys", team_heads)
    monkeypatch.setattr(move_to_team, "_team_holds", team_holds)
    monkeypatch.setattr(move_to_team, "_move", moved)
    return state


async def _move() -> Any:
    return await move_to_team.handle_move_to_team(
        MemoryMoveToTeamInput(org="o", namespace=_TO.team, memory_key="deploys")
    )


LABELLED = {
    # A removal of a namespace the home's default label holds.
    "removal": {"reach_removed": ["finance#0:default_label"]},
    # A removal of the team itself: no reader of the team needs it, and the team's row would
    # carry it, so the team would refuse a snapshot and an export.
    "removal_of_the_team": {"reach_removed": [f"{_TO.team}#2:everyone"]},
    "label_set": {"label_set_id": 7, "input_namespaces": ["r1#0"]},
}


@pytest.mark.parametrize("label", LABELLED.values(), ids=LABELLED.keys())
@pytest.mark.asyncio
async def test_a_labelled_note_is_not_moved(home: Any, label: dict[str, Any]) -> None:
    home.notes[_TO.home] = _note(**label)
    with pytest.raises(LabelledCopyRefusedError) as refused:
        await _move()
    assert (refused.value.status_code, refused.value.code) == (422, "LABELLED_COPY_REFUSED")
    assert "memory.move_to_team" in str(refused.value)
    assert home.reached == []


@pytest.mark.asyncio
async def test_a_shadow_note_the_caller_is_served_is_refused_not_missing(home: Any) -> None:
    """The caller's own note written from reads of other namespaces is stored in the home's
    shadow, under the home's name to the caller: the move says why it does not move it."""
    home.notes[_SHADOW] = _note(namespace=_SHADOW, label_set_id=7, input_namespaces=["r1#0"])
    home.served = (7,)
    with pytest.raises(LabelledCopyRefusedError) as refused:
        await _move()
    assert home.reached == []
    assert "~derived" not in str(refused.value)


@pytest.mark.asyncio
async def test_a_shadow_note_the_caller_is_not_served_answers_as_missing(home: Any) -> None:
    home.notes[_SHADOW] = _note(namespace=_SHADOW, label_set_id=7, input_namespaces=["r1#0"])
    with pytest.raises(NotFoundError):
        await _move()
    assert home.reached == []


@pytest.mark.asyncio
async def test_an_unlabelled_note_moves_and_the_team_can_still_be_snapshotted(home: Any) -> None:
    """The stubs let a note through: one that carries no label column moves, and the team's
    row carries none, so the team's snapshot takes the row during an upgrade too."""
    home.notes[_TO.home] = _note()
    assert await _move() == "moved"
    heads, row = home.reached
    assert (heads, row["namespace"], list(row["reach_removed"])) == ("team heads", _TO.team, [])
    assert not label_scope.is_labelled(row)


_TEAM_SHADOW = naming.shadow_of(_TO.team)
_HELD = "22222222-2222-2222-2222-222222222222"
_PERSON = "alice@acme.com"
_SAID, _OTHER = "a" * 64, "b" * 64


@pytest.fixture
def team(monkeypatch: pytest.MonkeyPatch) -> list[MemoryRow]:
    """The rows the team holds at the note's key, each read by id under the names its
    statement names (`reads._clickhouse_rows_by_ids`), for a caller whose label scope reads
    set 7 of the team's derived shadow; no pin guards the key."""
    stored: list[MemoryRow] = []

    async def heads(org: str, namespace: str, keys: Any, **_: Any) -> list[dict[str, Any]]:
        return [{"memory_id": str(r.memory_id), "status": r.status} for r in stored]

    async def no_pins(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    async def by_ids(_org: str, ids: Any, _names: str, params: Any, **_: Any) -> list[MemoryRow]:
        held = params.get("lk_n", [params.get("ns")])
        return [r for r in stored if str(r.memory_id) in ids and r.namespace in held]

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        shadows = {naming.shadow_of(t): (7,) for t in targets or ()}
        return label_scope.LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr("server.core.pg.enabled", lambda: False)
    monkeypatch.setattr(private_notes, "heads", heads)
    monkeypatch.setattr(move_to_team, "pinned_key_holders", no_pins)
    monkeypatch.setattr(reads, "_clickhouse_rows_by_ids", by_ids)
    monkeypatch.setattr(label_scope, "_loader", scope)
    return stored


@pytest.mark.parametrize("holder", ["kept", "labelled"])
@pytest.mark.asyncio
async def test_the_team_holds_the_notes_text_only_in_its_own_rows(
    team: list[MemoryRow], holder: str
) -> None:
    """Fails when the move asks whether the team holds the note's text of every row the
    caller reads at the team's key: the caller's kept version of the team's memory, which
    keeps its id beside the shared version in the team's derived shadow, or a labelled row
    of that shadow. The note would be retired behind it as `already_there`, though the
    team's own memory never holds that text. The move is refused as a taken key, naming the
    team's own memory, or nothing where the team holds none of its own."""
    note = _note(content_sha256=_SAID)
    if holder == "kept":
        team.append(_note(memory_id=_HELD, namespace=_TO.team, content_sha256=_OTHER))
        kept = [_TO.team, label_scope.kept_entry(_PERSON)]
        over = {"user_id": _PERSON, "input_namespaces": kept}
    else:
        over = {"input_namespaces": ["r1#0"]}
    team.append(
        _note(
            memory_id=_HELD,
            namespace=_TEAM_SHADOW,
            version=2,
            label_set_id=7,
            content_sha256=_SAID,
            **over,
        )
    )
    row = {
        "org": "o",
        "namespace": _TO.team,
        "agent": note.agent,
        "user_id": "-",
        "session_id": "-",
        "memory_key": note.memory_key,
        "tags": [],
    }
    with pytest.raises(KeyTakenError) as taken:
        await move_to_team._team_holds(row, note)
    assert taken.value.extra["team"]["memory_id"] == (_HELD if holder == "kept" else "")
