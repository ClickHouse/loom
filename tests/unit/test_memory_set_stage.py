"""A direct save says whether anyone decided it (`stage`) and where it applies
(`only_for`): memory.set, memory.pin and each memory.bulk_set entry store it as the tags
every reader reads, and refuse a session or branch the call does not name."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.errors import ScopeUnknownError, ValidationError
from server.core.hashing import sha256_value
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import write as write_mod
from server.memory.app.bulk_set import handle_memory_bulk_set
from server.memory.app.handlers import handle_memory_pin
from server.memory.domain.decision_schema import PROPOSED_TAG
from server.memory.domain.request_repo import (
    set_request_branch,
    set_request_lineage,
    set_request_repo,
)
from tests.unit.bulk_stubs import BatchEmbedder, StubCH, no_delete_in_flight, wire_stubs
from tests.unit.memory_store import MemoryStore, wire_memory_store

REPO = "0123456789"
BRANCH = ["scope:branch", "branch:feat/x", f"repo:{REPO}"]
SESSION = ["scope:session", "lineage:s-abc"]
KEY, VALUE = "ci_shards", "Run CI in four shards."


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)
    return store


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The outcome of each write, as `loom.memory.writes` counts it."""
    outcomes: list[str] = []
    monkeypatch.setattr(write_mod, "count_write", outcomes.append)
    return outcomes


@pytest.fixture
def on_branch() -> None:
    """The request names session s-abc on feat/x of `REPO`."""
    set_request_lineage("s-abc")
    set_request_repo(f"repo:{REPO}")
    set_request_branch("feat/x")


def _input(**fields: Any) -> MemorySetInput:
    identity = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u"}
    return MemorySetInput(
        **{**identity, "memory_key": KEY, "value": VALUE, "classify": False, **fields}
    )


async def _set(**fields: Any) -> Any:
    return await write_mod.handle_memory_set(_input(**fields))


def _tags(store: MemoryStore) -> list[str]:
    head = store.head(memory_key=KEY)
    assert head is not None
    return list(head["tags"])


@pytest.mark.usefixtures("on_branch")
@pytest.mark.parametrize(
    ("say", "tags"),
    [
        ({}, ["ci"]),
        ({"stage": "decided"}, ["ci"]),
        ({"stage": "undecided"}, ["ci", PROPOSED_TAG]),
        ({"only_for": "session"}, [*SESSION, "ci"]),
        ({"only_for": "branch"}, [*BRANCH, "ci"]),
        ({"only_for": "branch", "stage": "undecided"}, [*BRANCH, "ci", PROPOSED_TAG]),
    ],
)
async def test_a_save_stores_what_it_says(
    store: MemoryStore, say: dict[str, str], tags: list[str]
) -> None:
    out = await _set(tags=["ci"], **say)
    assert _tags(store) == tags
    assert out.advisories == []


async def test_the_session_a_save_names_scopes_it(store: MemoryStore) -> None:
    await _set(session_id="S-1", only_for="session")
    assert _tags(store) == ["scope:session", "lineage:s-1"]


@pytest.mark.parametrize(
    ("fields", "error", "message"),
    [
        ({"only_for": "session"}, ScopeUnknownError, "names no session"),
        ({"only_for": "branch"}, ScopeUnknownError, "names no branch and repository"),
        ({"stage": "undecided", "pinned": True}, ValidationError, "A pin decides"),
        (
            {"only_for": "session", "session_id": "s", "tags": ["scope:branch"]},
            ValidationError,
            "different scopes",
        ),
    ],
)
async def test_a_refused_save_writes_nothing(
    store: MemoryStore,
    counted: list[str],
    fields: dict[str, Any],
    error: type[ValidationError],
    message: str,
) -> None:
    with pytest.raises(error, match=message) as refused:
        await _set(**fields)
    assert refused.value.status_code == 422
    assert store.versions == [] and counted == ["rejected"]


async def test_a_pin_of_an_undecided_memory_is_refused(store: MemoryStore) -> None:
    with pytest.raises(ValidationError, match="A pin decides"):
        await handle_memory_pin(_input(stage="undecided"))
    assert store.versions == []


@pytest.mark.usefixtures("on_branch")
async def test_a_restatement_narrows_and_never_widens(store: MemoryStore) -> None:
    await _set(tags=["ci"])
    await _set(tags=["ci"], only_for="branch")
    assert _tags(store) == [*BRANCH, "ci"]
    # The same words with no `only_for` are no request to apply them everywhere.
    out = await _set(tags=["build"])
    assert _tags(store) == [*BRANCH, "build"]
    assert [a.split(":")[0] for a in out.advisories] == ["scope_kept"]
    # Other words under the key are a new rule, which applies everywhere.
    out = await _set(value="Run CI in eight shards.")
    assert _tags(store) == [] and out.advisories == []


async def test_a_restatement_decides_and_reopens(store: MemoryStore) -> None:
    for stage, tags in (
        ("undecided", [PROPOSED_TAG]),
        ("decided", []),
        ("undecided", [PROPOSED_TAG]),
    ):
        await _set(stage=stage)
        assert _tags(store) == tags


def _bulk(*entries: _BulkSetEntry, session_id: str = "s") -> MemoryBulkSetInput:
    return MemoryBulkSetInput(
        org="test",
        namespace="personal",
        agent="cursor",
        user_id="u",
        session_id=session_id,
        entries=list(entries),
    )


@pytest.fixture
def bulk_ch(monkeypatch: pytest.MonkeyPatch) -> StubCH:
    ch = StubCH()
    wire_stubs(monkeypatch, ch, BatchEmbedder(), [])
    no_delete_in_flight(monkeypatch)
    return ch


async def test_each_bulk_entry_says_its_own(bulk_ch: StubCH) -> None:
    await handle_memory_bulk_set(
        _bulk(
            _BulkSetEntry(memory_key="rule", value="Never push to main.", tags=["git"]),
            _BulkSetEntry(memory_key="now", value="Skip the slow tests.", only_for="session"),
            _BulkSetEntry(memory_key="idea", value="Squash-merge everything.", stage="undecided"),
        )
    )
    tags = {r["memory_key"]: r["tags"] for r in bulk_ch.rows_for("loom.memory")}
    assert tags == {
        "rule": ["git"],
        "now": ["scope:session", "lineage:s"],
        "idea": [PROPOSED_TAG],
    }


async def test_a_refused_bulk_entry_writes_none(bulk_ch: StubCH) -> None:
    with pytest.raises(ScopeUnknownError):
        await handle_memory_bulk_set(
            _bulk(
                _BulkSetEntry(memory_key="rule", value="Never push to main."),
                _BulkSetEntry(memory_key="now", value="Skip the slow tests.", only_for="branch"),
            )
        )
    assert bulk_ch.insert_calls == []


@pytest.mark.usefixtures("on_branch")
@pytest.mark.parametrize(
    ("say", "stored", "revised"),
    [
        ({"stage": "decided"}, [PROPOSED_TAG], []),
        ({"stage": "undecided"}, [], [PROPOSED_TAG]),
        ({"stage": "undecided"}, [PROPOSED_TAG], None),
        ({}, [PROPOSED_TAG], None),
        ({"only_for": "branch"}, [], BRANCH),
        ({"only_for": "branch"}, BRANCH, None),
        # No `only_for`: the scope stays, also when another label makes it a revision.
        ({}, BRANCH, None),
        ({"stage": "undecided"}, BRANCH, [*BRANCH, PROPOSED_TAG]),
    ],
)
async def test_the_same_bulk_bytes_with_another_stage_or_scope_are_a_revision(
    bulk_ch: StubCH, say: dict[str, Any], stored: list[str], revised: list[str] | None
) -> None:
    row = {"memory_key": KEY, "tags": stored, "content_sha256": sha256_value(VALUE)}
    bulk_ch.lookup_rows = StubCH([row]).lookup_rows
    out = await handle_memory_bulk_set(_bulk(_BulkSetEntry(memory_key=KEY, value=VALUE, **say)))
    written = [r["tags"] for r in bulk_ch.rows_for("loom.memory")]
    assert written == ([] if revised is None else [revised])
    assert (out.written[0].version == 0) == (revised is None)
