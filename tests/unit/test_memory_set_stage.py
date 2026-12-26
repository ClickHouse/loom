"""A direct save says whether anyone decided it (`stage`) and where it applies
(`only_for`): memory.set, memory.pin and each memory.bulk_set entry store it as the tags
every reader reads; a branch the call does not name is kept for its session, and a call that
names no session either is refused."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.errors import ScopeUnknownError, ValidationError
from server.core.hashing import sha256_value
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry
from server.memory.api.models_crud import MemorySetInput
from server.memory.api.models_move import MemoryMoveInput
from server.memory.app import conflicts, pipeline, private_notes, set_commit
from server.memory.app import write as write_mod
from server.memory.app.bulk_set import handle_memory_bulk_set
from server.memory.app.handlers import handle_memory_pin
from server.memory.app.move import handle_memory_move
from server.memory.domain import fact_scope, review_policy
from server.memory.domain.conflicts import ConflictResult
from server.memory.domain.decision_schema import PROPOSED_TAG
from server.memory.domain.protection import PEOPLE
from server.memory.domain.request_repo import (
    set_request_branch,
    set_request_lineage,
    set_request_repo,
)
from server.memory.domain.review_policy import NamespaceRules
from server.memory.store import conflict_candidates
from server.memory.store.conflict_candidates import PinnedHolder
from server.observability import invocation
from tests.unit.bulk_stubs import BatchEmbedder, StubCH, no_delete_in_flight, wire_stubs
from tests.unit.memory_store import MemoryStore, wire_memory_store

REPO = "0123456789"
BRANCH = ["scope:branch", "branch:feat/x", f"repo:{REPO}"]
SESSION = ["scope:session", "lineage:s-abc"]
# What a save for a branch advises in a call that names its repository alone.
NO_BRANCH = (
    "branch_unknown: this call names no branch, so the memory is kept for this session only. "
    "To keep it for a branch, save it again and add the tag `branch:<name>`."
)
# A rule only the assistant said, as a coding plugin captured it: undecided with no
# `decision:proposed` tag.
ASSISTANT_RULE = ["constraint", "source:claude-code", "source_role:assistant"]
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


@pytest.fixture
def by_mcp() -> Iterator[None]:
    """A save over a coding plugin's MCP connection, which names the conversation it opened
    with and the repository, and no lineage or branch."""
    set_request_repo(f"repo:{REPO}")
    with invocation.bind(invocation.from_headers({"x-loom-conversation-id": "S-ABC"})):
        yield


def _input(**fields: Any) -> MemorySetInput:
    identity = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u"}
    return MemorySetInput(
        **{
            **identity,
            "memory_key": KEY,
            "value": VALUE,
            "classify": False,
            "wait_for_verdict": True,  # these tests read the verdict in the answer
            **fields,
        }
    )


async def _set(**fields: Any) -> Any:
    return await write_mod.handle_memory_set(_input(**fields))


def _tags(store: MemoryStore, key: str = KEY) -> list[str]:
    head = store.head(memory_key=key)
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


@pytest.mark.usefixtures("by_mcp")
@pytest.mark.parametrize(
    ("only_for", "sent", "tags", "advisory"),
    [
        ("session", [], SESSION, ""),
        ("branch", [], SESSION, NO_BRANCH),
        ("branch", ["branch:Feat/X"], BRANCH, ""),
        ("branch", ["branch:main"], [*SESSION, "branch:main"], fact_scope.BRANCH_UNUSABLE_ADVISORY),
    ],
)
async def test_an_agents_save_is_kept_for_the_conversation_or_the_branch_it_tags(
    store: MemoryStore, only_for: str, sent: list[str], tags: list[str], advisory: str
) -> None:
    out = await _set(only_for=only_for, tags=sent)
    assert _tags(store) == tags
    assert out.advisories == ([advisory] if advisory else [])


TAGGED = ["branch:feat/x", f"repo:{REPO}"]
ONE_REPO = "repository: send one `repo:<id>` tag, whose id is 10 hex digits"
OTHER_BRANCH = "`branch:` tag names main, master or no valid branch. Name another"


async def test_a_client_that_sends_no_header_saves_for_a_branch_by_tags(store: MemoryStore) -> None:
    out = await _set(only_for="branch", tags=["ci", *TAGGED])
    assert _tags(store) == [*BRANCH, "ci"] and out.advisories == []
    # With no branch, the advisory names the tag that is missing.
    session = {"memory_key": "now", "value": "Run CI once.", "session_id": "s-abc"}
    out = await _set(**session, only_for="branch", tags=TAGGED[1:])
    assert _tags(store, "now") == [*SESSION, *TAGGED[1:]]
    assert out.advisories == [NO_BRANCH]


@pytest.mark.usefixtures("on_branch")
async def test_the_repository_a_request_names_outranks_the_saves_tag(store: MemoryStore) -> None:
    await _set(only_for="branch", tags=["branch:feat/x", "repo:9999999999"])
    assert _tags(store) == BRANCH


@pytest.mark.parametrize(
    ("tags", "lacks"),
    [
        (TAGGED[:1], "repository: add the tag `repo:<id>`"),
        (TAGGED[1:], "branch: add the tag `branch:<name>`"),
        # A tag that counts for nothing is not one to add.
        ([*TAGGED, "repo:9999999999"], ONE_REPO),
        (["branch:feat/x", "repo:acme/api"], ONE_REPO),
        (["branch:main", TAGGED[1]], f"branch: its {OTHER_BRANCH}"),
        (
            ["branch:main"],
            f"branch and repository, and no session. Its {OTHER_BRANCH} and add the tag "
            "`repo:<id>`",
        ),
        (
            ["repo:acme/api"],
            "branch and repository, and no session. Add the tag `branch:<name>` and "
            f"{ONE_REPO.removeprefix('repository: ')}",
        ),
    ],
)
async def test_tags_that_name_no_branch_or_no_repository_are_refused(
    store: MemoryStore, tags: list[str], lacks: str
) -> None:
    with pytest.raises(ScopeUnknownError) as refused:
        await _set(only_for="branch", tags=tags)
    assert refused.value.message == (
        f"This call names no {lacks}, or pass session_id. Do not save it without only_for."
    )
    assert store.versions == []


@pytest.mark.usefixtures("by_mcp", "on_branch")
async def test_the_line_a_request_names_outranks_its_conversation(store: MemoryStore) -> None:
    set_request_lineage("s-parent")
    await _set(only_for="session")
    assert _tags(store) == ["scope:session", "lineage:s-parent"]
    out = await _set(value="Run CI once.", only_for="branch")
    assert _tags(store) == BRANCH and out.advisories == []


async def test_a_conversation_that_names_no_session_keeps_nothing(store: MemoryStore) -> None:
    with invocation.bind({"conversation_id": "-"}):
        for only_for in ("session", "branch"):
            with pytest.raises(ScopeUnknownError, match="pass session_id"):
                await _set(only_for=only_for)
    assert store.versions == []


@pytest.mark.usefixtures("by_mcp")
async def test_a_text_kept_for_a_branch_stays_there_when_no_branch_is_named(
    store: MemoryStore,
) -> None:
    await _set(only_for="branch", tags=["branch:feat/x"])
    out = await _set(only_for="branch", tags=["ci"])
    assert _tags(store) == [*BRANCH, "ci"]
    assert out.advisories == [fact_scope.KEPT_ADVISORY]
    # Another text under the key is a memory of its own.
    out = await _set(value="Run CI once.", only_for="branch")
    assert _tags(store) == SESSION
    assert out.advisories == [NO_BRANCH]


@pytest.mark.usefixtures("by_mcp")
async def test_a_pin_and_a_private_note_say_that_no_branch_was_named(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = await handle_memory_pin(_input(only_for="branch"))
    assert _tags(store) == SESSION
    assert out.advisories == [NO_BRANCH]

    async def nothing(*_: Any, **__: Any) -> list[Any]:
        return []

    to = private_notes.Addressed("n", "team", "ann@acme.test", "o", "")
    monkeypatch.setattr(private_notes, "addressed", lambda: to)
    monkeypatch.setattr(private_notes.store, "heads", nothing)
    monkeypatch.setattr(private_notes, "_records", nothing)
    out = await _set(memory_key="note", private=True, only_for="branch")
    assert _tags(store, "note") == [*SESSION, "private-to:team"]
    assert out.advisories == [NO_BRANCH]


async def test_a_pin_of_an_undecided_memory_is_refused(store: MemoryStore) -> None:
    with pytest.raises(ValidationError, match="A pin decides"):
        await handle_memory_pin(_input(stage="undecided"))
    assert store.versions == []


async def test_a_pinned_memory_is_not_said_again_as_undecided(
    store: MemoryStore, counted: list[str]
) -> None:
    await _set(pinned=True)
    with pytest.raises(ValidationError, match="A pin decides"):
        await _set(stage="undecided")
    assert len(store.versions) == 1 and _tags(store) == []
    assert counted == ["rejected"]


@pytest.mark.usefixtures("on_branch")
async def test_a_moved_memory_keeps_applying_where_it_did(store: MemoryStore) -> None:
    """The new key holds the same text for one branch: the row moved onto it applies
    everywhere, as it did, and the move retires its source."""
    await _set(only_for="branch")
    await _set(memory_key="old_key", tags=["ci"])
    identity = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u"}
    out = await handle_memory_move(MemoryMoveInput(**identity, from_key="old_key", to_key=KEY))
    assert _tags(store) == ["ci"]
    assert out.redirected and out.advisories == []


@pytest.fixture
def merges(store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every write under a key but `KEY` merges into the row `KEY` holds."""

    async def check(*, memory_key: str, **_: Any) -> ConflictResult:
        head = store.head(memory_key=KEY)
        if head is None or memory_key == KEY:
            return ConflictResult(verdict="clear", peers=[])
        return ConflictResult(verdict="merge", peers=[], existing_memory_id=head["memory_id"])

    monkeypatch.setattr(conflicts, "check_on_commit", check)


@pytest.mark.usefixtures("merges")
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    ("stored", "say", "told"),
    [
        ("undecided", {"stage": "decided"}, True),
        ("undecided", {}, True),
        ("undecided", {"pinned": True}, True),
        ("undecided", {"stage": "undecided"}, False),
        ("decided", {"stage": "decided"}, False),
    ],
)
async def test_a_decided_save_merged_into_an_idea_says_it_is_undecided(
    store: MemoryStore, stored: str, say: dict[str, Any], told: bool, dry_run: bool
) -> None:
    await _set(stage=stored)
    out = await _set(memory_key="new_key", dry_run=dry_run, **say)
    assert (out.conflict_verdict, out.merged_into_key, out.noop) == ("merge", KEY, True)
    assert [a.split(":")[0] for a in out.advisories] == (["still_undecided"] if told else [])
    assert len(store.versions) == 1


@pytest.mark.usefixtures("merges")
async def test_a_merge_names_no_idea_the_caller_may_not_read(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _set(stage="undecided")
    monkeypatch.setattr(set_commit, "_peer_in_read_scope", lambda _peer: False)
    out = await _set(memory_key="new_key", stage="decided")
    assert out.conflict_verdict == "merge" and out.advisories == []


@pytest.mark.usefixtures("on_branch")
async def test_a_restatement_narrows_and_never_widens(store: MemoryStore) -> None:
    await _set(tags=["ci"])
    await _set(tags=["ci"], only_for="branch")
    assert _tags(store) == [*BRANCH, "ci"]
    # The same words with no `only_for` are no request to apply them everywhere, nor on the
    # same branch of the repository MCP tags the save with.
    out = await _set(tags=["build", "repo:9999999999"])
    assert _tags(store) == [*BRANCH, "build"]
    assert [a.split(":")[0] for a in out.advisories] == ["scope_kept"]
    # Other words under the key are a new rule, which applies everywhere.
    out = await _set(value="Run CI in eight shards.")
    assert _tags(store) == [] and out.advisories == []


@pytest.fixture
def pin_elsewhere(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Another agent's pinned memory holds `KEY` with another text in one scope."""

    def hold(scope_id: str, **held: Any) -> None:
        sha = sha256_value("Run it once.")
        pin = PinnedHolder(scope_id, "pin-1", "u", "-", sha, own=False, **held)

        async def holders(
            _ch: Any, _writer: Any, keys: Collection[str], scope_ids: Collection[str], **_: Any
        ) -> dict[tuple[str, str], PinnedHolder]:
            return {(KEY, scope_id): pin} if KEY in keys and scope_id in scope_ids else {}

        monkeypatch.setattr(conflict_candidates, "pinned_key_holders", holders)

    return hold


@pytest.mark.pinned_holders
@pytest.mark.usefixtures("on_branch")
async def test_a_repeat_meets_the_pin_of_the_scope_it_keeps(
    store: MemoryStore, pin_elsewhere: Callable[..., None]
) -> None:
    pin_elsewhere("everywhere")
    await _set(only_for="branch")
    out = await _set(tags=["ci"])
    assert _tags(store) == [*BRANCH, "ci"]
    assert [a.split(":")[0] for a in out.advisories] == ["scope_kept"]
    # No read serves the memory: its text again would stand beside the pin of its branch.
    store.versions[-1]["status"] = "superseded"
    pin_elsewhere(fact_scope.scope_id(BRANCH, "-"))
    with pytest.raises(HTTPException) as refused:
        await _set()
    assert refused.value.detail["pinned_blocker_id"] == "pin-1"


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
def vectors() -> list[dict[str, Any]]:
    """The embedding rows a batch inserts."""
    return []


@pytest.fixture
def bulk_ch(monkeypatch: pytest.MonkeyPatch, vectors: list[dict[str, Any]]) -> StubCH:
    ch = StubCH()
    wire_stubs(monkeypatch, ch, BatchEmbedder(), vectors)
    no_delete_in_flight(monkeypatch)
    return ch


def _store_row(ch: StubCH, tags: list[str], **columns: Any) -> None:
    """`KEY` holds `VALUE` with `tags` before the batch."""
    row = {"memory_key": KEY, "tags": tags, "content_sha256": sha256_value(VALUE), **columns}
    ch.lookup_rows = StubCH([row]).lookup_rows


def _entry(**fields: Any) -> _BulkSetEntry:
    return _BulkSetEntry(**{"memory_key": KEY, "value": VALUE, **fields})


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


@pytest.mark.usefixtures("by_mcp")
async def test_each_bulk_entry_for_a_branch_nobody_named_says_so(bulk_ch: StubCH) -> None:
    _store_row(bulk_ch, BRANCH)
    here = {"only_for": "branch"}
    out = await handle_memory_bulk_set(
        _bulk(
            _BulkSetEntry(memory_key="now", value="Skip the slow tests.", **here),
            _BulkSetEntry(memory_key="x", value="Use X.", tags=["branch:feat/x"], **here),
            _entry(**here),  # kept for a branch already
            _entry(sensitivity="medium", **here),
            _BulkSetEntry(memory_key="rule", value="Never push to main."),
        )
    )
    tags = [(r["memory_key"], r["tags"]) for r in bulk_ch.rows_for("loom.memory")]
    assert tags == [
        ("now", ["scope:session", "lineage:s"]),  # the session named, before the conversation
        ("x", BRANCH),
        (KEY, [*BRANCH, "sensitivity:medium"]),
        ("rule", []),
    ]
    told = [r.advisories for r in out.written]
    assert told == [[NO_BRANCH], [], [], [], []]
    assert ["advisories" in r for r in out.model_dump()["written"]] == [bool(t) for t in told]


async def test_a_bulk_entry_names_its_branch_and_repository_by_tags(bulk_ch: StubCH) -> None:
    here = {"only_for": "branch"}
    out = await handle_memory_bulk_set(
        _bulk(
            _BulkSetEntry(memory_key="x", value="Use X.", tags=TAGGED, **here),
            _BulkSetEntry(memory_key="now", value="Skip the slow tests.", tags=TAGGED[1:], **here),
        )
    )
    tags = {r["memory_key"]: r["tags"] for r in bulk_ch.rows_for("loom.memory")}
    assert tags == {"x": BRANCH, "now": ["scope:session", "lineage:s", TAGGED[1]]}
    assert [r.advisories for r in out.written] == [[], [NO_BRANCH]]


async def test_a_refused_bulk_entry_writes_none(bulk_ch: StubCH) -> None:
    with pytest.raises(ScopeUnknownError) as refused:
        await handle_memory_bulk_set(
            _bulk(
                _BulkSetEntry(memory_key="rule", value="Never push to main."),
                _BulkSetEntry(memory_key="now", value="Skip the slow tests.", only_for="branch"),
                session_id="-",
            )
        )
    assert refused.value.extra["memory_key"] == "now"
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
        # No `stage`: an idea stays one, unless a pin decides it.
        ({"only_for": "branch"}, [PROPOSED_TAG], [*BRANCH, PROPOSED_TAG]),
        ({"sensitivity": "medium"}, [PROPOSED_TAG], [PROPOSED_TAG, "sensitivity:medium"]),
        ({"pinned": True}, [PROPOSED_TAG], []),
        # So does one that reads undecided by who said it.
        ({"stage": "decided"}, ASSISTANT_RULE, []),
        ({"stage": "undecided"}, ASSISTANT_RULE, None),
        ({"sensitivity": "medium"}, ASSISTANT_RULE, [PROPOSED_TAG, "sensitivity:medium"]),
        ({"pinned": True}, ASSISTANT_RULE, []),
        # `decided` with those tags sent again leaves it undecided, so it changes nothing.
        ({"stage": "decided", "tags": ASSISTANT_RULE}, ASSISTANT_RULE, None),
        (
            {"stage": "decided", "tags": ASSISTANT_RULE},
            [*ASSISTANT_RULE, PROPOSED_TAG],
            ASSISTANT_RULE,
        ),
    ],
)
async def test_the_same_bulk_bytes_with_another_stage_or_scope_are_a_revision(
    bulk_ch: StubCH, say: dict[str, Any], stored: list[str], revised: list[str] | None
) -> None:
    _store_row(bulk_ch, stored)
    out = await handle_memory_bulk_set(_bulk(_entry(**say)))
    written = [r["tags"] for r in bulk_ch.rows_for("loom.memory")]
    assert written == ([] if revised is None else [revised])
    assert (out.written[0].version == 0) == (revised is None)


@pytest.mark.pinned_holders
@pytest.mark.usefixtures("by_mcp")
@pytest.mark.parametrize("say", [{}, {"only_for": "branch"}], ids=["no-scope", "no-branch-named"])
@pytest.mark.parametrize(
    ("status", "scope_id", "written"),
    [
        ("active", "everywhere", [[*BRANCH, "sensitivity:medium"]]),
        # No read serves the memory: its text again would stand beside the pin.
        ("superseded", fact_scope.scope_id(BRANCH, "s"), []),
    ],
)
async def test_a_bulk_repeat_meets_the_pin_of_the_scope_it_keeps(
    bulk_ch: StubCH,
    pin_elsewhere: Callable[..., None],
    say: dict[str, Any],
    status: str,
    scope_id: str,
    written: list[list[str]],
) -> None:
    pin_elsewhere(scope_id)
    _store_row(bulk_ch, BRANCH, status=status)
    out = await handle_memory_bulk_set(_bulk(_entry(sensitivity="medium", **say)))
    assert [r["tags"] for r in bulk_ch.rows_for("loom.memory")] == written
    assert out.skipped_pinned == ([] if written else [KEY])


@pytest.mark.pinned_holders
@pytest.mark.usefixtures("by_mcp")
@pytest.mark.parametrize("say", [{}, {"only_for": "branch"}], ids=["no-scope", "no-branch-named"])
async def test_a_bulk_pin_stands_beside_no_persons_pin_of_the_scope_it_keeps(
    bulk_ch: StubCH, pin_elsewhere: Callable[..., None], say: dict[str, Any]
) -> None:
    pin_elsewhere(fact_scope.scope_id(BRANCH, "s"), held_by="pin")
    _store_row(bulk_ch, BRANCH)
    with review_policy.known({("test", "personal"): NamespaceRules("", PEOPLE)}):
        out = await handle_memory_bulk_set(_bulk(_entry(pinned=True, **say)))
    assert bulk_ch.rows_for("loom.memory") == []
    assert out.skipped_protected == [KEY]


@pytest.mark.usefixtures("on_branch")
@pytest.mark.parametrize(
    ("stored", "batch", "landed"),
    [
        # A relabel keeps the scope an earlier entry of the batch gave the key.
        (
            None,
            [{"only_for": "branch"}, {"sensitivity": "medium"}],
            [BRANCH, [*BRANCH, "sensitivity:medium"]],
        ),
        # So does an idea an earlier entry stored by who said it.
        (
            None,
            [{"tags": ASSISTANT_RULE}, {"sensitivity": "medium"}],
            [ASSISTANT_RULE, [PROPOSED_TAG, "sensitivity:medium"]],
        ),
        (
            None,
            [{"tags": ASSISTANT_RULE}, {"tags": ASSISTANT_RULE, "stage": "decided"}],
            [ASSISTANT_RULE],
        ),
        # The stored scope went with the text an earlier entry replaced.
        (BRANCH, [{"value": "Run CI in eight shards."}, {}], [[], []]),
        ([PROPOSED_TAG], [{"value": "Run CI in eight shards."}, {}], [[], []]),
    ],
)
async def test_a_repeat_in_a_batch_keeps_what_its_key_holds_by_then(
    bulk_ch: StubCH,
    vectors: list[dict[str, Any]],
    stored: list[str] | None,
    batch: list[dict[str, Any]],
    landed: list[list[str]],
) -> None:
    if stored is not None:
        _store_row(bulk_ch, stored)
    await handle_memory_bulk_set(_bulk(*(_entry(**say) for say in batch)))
    assert [r["tags"] for r in bulk_ch.rows_for("loom.memory")] == landed
    assert [v["tags"] for v in vectors] == landed


@pytest.mark.usefixtures("on_branch")
@pytest.mark.parametrize(
    ("everywhere", "answer", "listed"),
    [
        (ConflictResult(verdict="clear", peers=[]), "clear", {}),
        (
            ConflictResult(verdict="merge", peers=[], existing_memory_id="standing"),
            "merge",
            {"merged": [KEY, KEY]},
        ),
        (
            ConflictResult(verdict="rejected", peers=[], pinned_blocker_id="pin"),
            "rejected",
            {"rejected_pinned": [KEY]},
        ),
        (None, "", {"unchecked": 1}),
    ],
)
async def test_a_repeat_of_an_entry_that_did_not_land_is_judged_where_it_applies(
    bulk_ch: StubCH,
    vectors: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    everywhere: ConflictResult | None,
    answer: str,
    listed: dict[str, Any],
) -> None:
    """The branch entry merges into a row of its branch, so its repeat applies everywhere:
    the memories that apply everywhere decide it (`everywhere`; None: that check fails), as
    they do when the two are saved one after the other."""
    checks: list[tuple[tuple[str, ...], list[float]]] = []

    async def check(
        *, write_scope: tuple[str, ...], new_embedding: list[float], **_: Any
    ) -> ConflictResult:
        checks.append((write_scope, new_embedding))
        if write_scope != fact_scope.EVERYWHERE_KEY:
            return ConflictResult(verdict="merge", peers=[], existing_memory_id="on-the-branch")
        if everywhere is None:
            raise RuntimeError("the peers could not be read")
        return everywhere

    monkeypatch.setattr(conflicts, "check_on_commit", check)
    out = await handle_memory_bulk_set(
        _bulk(_entry(only_for="branch"), _entry(sensitivity="medium"))
    )
    branch = fact_scope.scope_key(BRANCH, "s")
    assert [scope for scope, _ in checks] == [branch, branch, fact_scope.EVERYWHERE_KEY]
    assert checks[2][1] == checks[1][1]
    assert [r.conflict_verdict for r in out.written] == ["merge", answer]
    lists = {"merged": [KEY], "rejected_pinned": [], "unchecked": 0, **listed}
    assert {name: getattr(out, name) for name in lists} == lists
    landed = [] if answer in ("merge", "rejected") else [["sensitivity:medium"]]
    for rows in (bulk_ch.rows_for("loom.memory"), vectors):
        assert [r["tags"] for r in rows] == landed


@pytest.mark.parametrize("stored_pin", [True, False])
async def test_a_bulk_entry_does_not_reopen_a_pinned_memory(
    bulk_ch: StubCH, stored_pin: bool
) -> None:
    entries = [_entry(stage="undecided")]
    if stored_pin:
        _store_row(bulk_ch, [], pinned=1)
    else:
        entries.insert(0, _entry(pinned=True))
    out = await handle_memory_bulk_set(_bulk(*entries))
    assert out.skipped_pinned == [KEY]
    assert (out.written[-1].conflict_verdict, out.written[-1].version) == ("pinned", 0)
    written = [(r["pinned"], r["tags"]) for r in bulk_ch.rows_for("loom.memory")]
    assert written == ([] if stored_pin else [(1, [])])


@pytest.mark.parametrize("idea", [[PROPOSED_TAG], ASSISTANT_RULE])
async def test_a_bulk_entry_decides_an_idea_under_its_pin(bulk_ch: StubCH, idea: list[str]) -> None:
    """The tags of a pinned idea still say undecided, and a later unpin would read them."""
    _store_row(bulk_ch, idea, pinned=1)
    await handle_memory_bulk_set(_bulk(_entry(stage="decided")))
    assert [(r["pinned"], r["tags"]) for r in bulk_ch.rows_for("loom.memory")] == [(1, [])]


async def test_a_captured_rule_applies_everywhere_over_a_scoped_save(
    bulk_ch: StubCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The extractor labels each fact, so one with no scope says that it applies
    everywhere, where a caller's entry only leaves the scope out."""

    async def keep_all(_ch: Any, _scope: Any, entries: list[Any]) -> tuple[list[Any], list[Any]]:
        return entries, []

    monkeypatch.setattr(pipeline, "drop_deleted_values", keep_all)
    monkeypatch.setattr("server.core.ch.get_client", lambda: bulk_ch)
    _store_row(bulk_ch, BRANCH)
    identity = {"org": "test", "namespace": "personal", "agent": "cursor", "user_id": "u"}
    state = pipeline.WorkflowState(**identity, session_id="s", messages=[])
    await pipeline._write_entries(state, [_entry(tags=["ci"])], {})
    assert [r["tags"] for r in bulk_ch.rows_for("loom.memory")] == [["ci"]]
