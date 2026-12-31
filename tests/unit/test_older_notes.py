"""memory.set's `older`: the earlier notes near a new one that a save waiting for its verdict
lists, and what keeps a note out of the list (`server/memory/app/older_notes.py`)."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any

import pytest

from server.core.hashing import sha256_value
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import ReadFilters, read_filters_bound
from server.memory.api.models_crud import MemorySetInput, MemorySetOutput
from server.memory.app import conflicts as cf
from server.memory.app import older_notes, restates
from server.memory.app import write as write_mod
from server.memory.app.sensitivity_level import ON_LOOP_CHARS
from server.memory.domain.conflicts import ConflictResult
from server.memory.store.rows import MemoryRow, _hydrate, identity_key
from server.settings import settings
from server.transport.mcp_defaults import mcp_default_arguments
from tests.unit.test_memory_set_verdict import _CH, _NOW, _input, _wire

_CHECK = cf.check_on_commit  # `_wire` replaces it with a fixed verdict
_OLD = "Production access needs a ticket"
_NEW = {
    "namespace": "personal",
    "user_id": "-",
    "session_id": "-",
    "memory_type": "semantic",
    "tags": [],
    "valid_at": None,
    "valid_to": None,
}


def _stored(key: str = "access", **changed: Any) -> dict[str, Any]:
    """A row as the keyed read answers it: written two hours before `_NOW`."""
    written = _NOW - timedelta(hours=2)
    return {
        "org": "test",
        "namespace": "personal",
        "agent": "cursor",
        "user_id": "-",
        "session_id": "-",
        "memory_id": f"id-{key}",
        "memory_key": key,
        "memory_type": "semantic",
        "value": json.dumps(_OLD),
        "confidence": 0.9,
        "version": 7,
        "pinned": 0,
        "status": "active",
        "tags": [],
        "created_at": written,
        "updated_at": written,
        "source_class": "asserted",
    } | changed


async def _picked(old: dict[str, Any], new: dict[str, Any] | None = None) -> bool:
    rows = [_hydrate(_stored(**old))]
    return await older_notes.pick(rows, _NEW | (new or {}), now=_NOW, limit=5) == rows


# --- which notes are listed --------------------------------------------------


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ({}, {}),
        ({"status": "conflicted"}, {}),
        ({"agent": "another-agent", "session_id": "s9"}, {}),
        ({"user_id": "u"}, {"user_id": "u"}),
        ({"tags": ["repo:a", "team"]}, {"tags": ["repo:a"]}),
        (
            {"tags": ["scope:session"], "session_id": "s"},
            {"tags": ["scope:session"], "session_id": "s"},
        ),
        ({"updated_at": _NOW - timedelta(hours=1)}, {}),
        ({"valid_at": _NOW - timedelta(days=9)}, {"valid_at": _NOW - timedelta(days=9)}),
        ({"lock_mode": "read_only", "lock_until": _NOW - timedelta(days=1)}, {}),
    ],
)
async def test_a_note_the_writer_could_rightly_change_is_listed(
    old: dict[str, Any], new: dict[str, Any]
) -> None:
    assert await _picked(old, new)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # Whose it is and who may read it.
        ({"namespace": "other"}, {}),
        ({"namespace": "personal~derived"}, {}),
        ({"user_id": "u"}, {}),
        ({}, {"user_id": "u"}),
        ({"user_id": "u"}, {"user_id": "v"}),
        ({"tags": ["private-to:team"]}, {}),
        # Where it applies.
        ({"tags": ["scope:session"], "session_id": "s"}, {}),
        (
            {"tags": ["scope:session"], "session_id": "s"},
            {"tags": ["scope:session"], "session_id": "t"},
        ),
        ({"tags": ["scope:branch", "repo:a", "branch:b"]}, {"tags": ["repo:a"]}),
        ({"tags": ["scope:person", "person:p"]}, {}),
        ({"tags": ["repo:a"]}, {}),
        ({}, {"tags": ["repo:a"]}),
        ({"tags": ["repo:a"]}, {"tags": ["repo:b"]}),
        # What it is.
        ({"memory_type": "preference"}, {}),
        ({"value": json.dumps({"access": "ticket"})}, {}),
        ({"sensitivity": "high"}, {}),
        ({"value": json.dumps("The card is 4111 1111 1111 1111")}, {}),
        # Not served, or served no longer than a date it names.
        ({"tombstoned_at": _NOW - timedelta(minutes=5)}, {}),
        ({"status": "duplicate"}, {}),
        ({"status": "superseded"}, {}),
        ({"status": "proposed"}, {}),
        ({"expires_at": _NOW - timedelta(days=1)}, {}),
        ({"valid_to": _NOW - timedelta(days=1)}, {}),
        ({"valid_to": _NOW + timedelta(days=36500)}, {}),
        ({"tags": ["decision:proposed"]}, {}),
        # Not the agent's to change.
        ({"pinned": 1}, {}),
        ({"lock_mode": "read_only"}, {}),
        ({"lock_mode": "no_delete"}, {}),
        (
            {
                "verified_by": "human:ann@example.com",
                "content_sha256": sha256_value(_OLD),
                "verified_sha256": sha256_value(_OLD),
            },
            {},
        ),
        # When.
        ({"updated_at": _NOW - timedelta(minutes=59)}, {}),
        ({"valid_at": _NOW + timedelta(days=1)}, {}),
        ({"valid_at": _NOW - timedelta(days=8)}, {"valid_at": _NOW - timedelta(days=9)}),
        ({}, {"valid_to": _NOW - timedelta(days=9)}),
    ],
)
async def test_any_other_note_is_left_out(old: dict[str, Any], new: dict[str, Any]) -> None:
    assert not await _picked(old, new)


async def test_values_are_read_last_and_only_as_far_as_the_limit_reaches(monkeypatch) -> None:
    read: list[str] = []

    async def level(text: str, *, read_before: int) -> str:
        assert read_before == sum(map(len, read))
        read.append(text)
        return "high" if text == "secret" else ""

    monkeypatch.setattr(older_notes, "detect_level", level)
    rows = [
        _hydrate(_stored(text, value=json.dumps(text), pinned=text == "pinned"))
        for text in ("pinned", "secret", "a", "b", "c")
    ]
    picked = await older_notes.pick(rows, _NEW, now=_NOW, limit=2)
    assert [r.memory_key for r in picked] == ["a", "b"] and read == ["secret", "a", "b"]


async def test_long_values_are_read_in_turns_with_the_loop() -> None:
    """A read of long notes can be cut, and other requests run beside it; a secret at the end
    of one is still found."""
    long = "a plain word " * 3_000
    rows = [
        _hydrate(_stored("plain", value=json.dumps(long))),
        _hydrate(_stored("secret", value=json.dumps(long + "The card is 4111 1111 1111 1111"))),
    ]
    turns = 0

    async def others() -> None:
        nonlocal turns
        while True:
            await asyncio.sleep(0)
            turns += 1

    beside = asyncio.create_task(others())
    picked = await older_notes.pick(rows, _NEW, now=_NOW, limit=5)
    beside.cancel()
    assert picked == rows[:1] and turns >= sum(len(r.value) for r in rows) // ON_LOOP_CHARS


async def test_a_narrowed_request_lists_only_the_rows_it_reads() -> None:
    mine = {"user_id": "u", "session_id": "s"}
    for scope, listed in (
        (ReadFilters(scope="own_session", user_id="u", session_id="s"), [True, False]),
        (ReadFilters(scope="own_user", user_id="u", session_id=None), [True, True]),
        (ReadFilters(scope="own_user", user_id="v", session_id=None), [False, False]),
    ):
        with read_filters_bound(None, scope):
            got = [
                await _picked(mine, {"user_id": "u"}),
                await _picked(mine | {"session_id": "t"}, {"user_id": "u"}),
            ]
        assert got == listed


# --- the read ----------------------------------------------------------------


def _near(rows: list[dict[str, Any]], similarity: float = 0.7) -> list[Any]:
    return [(identity_key(r)[1:], similarity) for r in rows]


def _keyed(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> list[list[Any]]:
    """`rows` are what the keyed read finds; returns the keys of each read sent."""
    reads: list[list[Any]] = []
    stored = {identity_key(r): _hydrate(r) for r in rows}

    async def by_keys(keys: list[Any], **_: Any) -> dict[Any, MemoryRow]:
        reads.append(keys)
        return {k: stored[k] for k in keys if k in stored}

    monkeypatch.setattr(older_notes, "memory_rows_by_identity_keys", by_keys)
    monkeypatch.setattr(older_notes, "naive_utc_now", lambda: _NOW)
    return reads


@pytest.fixture
def _uncalibrated(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(*_: Any) -> None:
        return None

    monkeypatch.setattr(older_notes, "resolve_calibration", none)
    monkeypatch.setattr(older_notes, "effective_abstain_threshold", lambda scalar, _: 0.6)


async def test_the_nearest_are_listed_first_up_to_the_setting(monkeypatch, _uncalibrated) -> None:
    rows = [_stored(f"k{i:02}") for i in range(25)]
    reads = _keyed(monkeypatch, list(reversed(rows)))
    listed = await older_notes._read(_input(), _NEW, _near(rows))
    assert [r.memory_key for r in listed] == ["k00", "k01", "k02", "k03", "k04"]
    assert [len(keys) for keys in reads] == [older_notes.READ_KEYS]
    monkeypatch.setattr(settings, "memory_set_older_max", 2)
    assert len(await older_notes._read(_input(), _NEW, _near(rows))) == 2


async def test_no_note_below_the_abstain_threshold_is_read(monkeypatch, _uncalibrated) -> None:
    near, far = _stored("near"), _stored("far")
    reads = _keyed(monkeypatch, [near, far])
    listed = await older_notes._read(_input(), _NEW, [*_near([near], 0.6), *_near([far], 0.59)])
    assert [r.memory_key for r in listed] == ["near"] and reads == [[identity_key(near)]]
    assert await older_notes._read(_input(), _NEW, _near([far], 0.5)) == [] and len(reads) == 1


async def test_a_note_the_label_scope_leaves_out_is_not_listed(monkeypatch, _uncalibrated) -> None:
    lapsed, plain = _stored("lapsed", reach_removed=["hr#0:everyone"]), _stored("plain")
    _keyed(monkeypatch, [lapsed, plain])

    async def scope(org: str, targets: list[str]) -> LabelScope:
        assert (org, targets) == ("test", ["personal"])
        return LabelScope(targets=("personal",), unheld={"personal": ("hr#0:everyone",)})

    monkeypatch.setattr(older_notes.label_scope, "scope", scope)
    listed = await older_notes._read(_input(), _NEW, _near([lapsed, plain]))
    assert [r.memory_key for r in listed] == ["plain"]


async def test_each_verdict_read_replaces_the_candidates_noted(monkeypatch) -> None:
    ch = _CH()
    found: list[dict[str, Any]] = []

    async def candidates(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return found

    monkeypatch.setattr(cf, "peer_candidates", candidates)
    params = {"org": "test", "ns": "personal", "max_dist": -1.0}

    async def read(key: str, dist: float) -> None:
        found[:] = [_stored(key) | {"dist": dist}]
        await cf.nearest_peer_rows(ch, params, write_scope=("everywhere",))

    near: list[Any] = []
    with cf.nearest_noted(near):
        await read("a", 0.5)
        await read("b", 0.25)
    noted = [(("personal", "cursor", "-", "-", "b"), 0.75)]
    assert near == noted
    await read("c", 0.1)
    with cf.nearest_noted(None):
        await read("d", 0.1)
    assert near == noted


# --- a save ------------------------------------------------------------------


def _save(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]],
    verdict: ConflictResult | None = None,
) -> tuple[_CH, list[list[Any]]]:
    """A save whose verdict reads `rows` as its nearest candidates, none of them a peer."""
    ch, _ = _wire(monkeypatch, verdict or ConflictResult(verdict="clear", peers=[]))
    if verdict is None:
        monkeypatch.setattr(cf, "check_on_commit", _CHECK)

    async def candidates(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [r | {"dist": 0.35} for r in rows]

    monkeypatch.setattr(cf, "peer_candidates", candidates)
    monkeypatch.setattr(settings, "auth_required", False)  # every row is the one user's
    return ch, _keyed(monkeypatch, rows)


async def test_a_save_that_waits_for_its_verdict_lists_the_notes_near_it(monkeypatch) -> None:
    rows = [
        _stored("access", valid_at=_NOW - timedelta(days=3)),
        _stored("copied", source_class="imported"),
    ]
    ch, reads = _save(monkeypatch, rows)
    out = await write_mod.handle_memory_set_op(_input())
    assert [t for t, _ in ch.inserts] == ["loom.memory", "loom.memory_embeddings"]
    assert (out.conflict_verdict, out.status, out.peers) == ("clear", "active", [])
    assert out.model_dump(mode="json")["older"] == [
        {"memory_key": "access", "excerpt": _OLD, "stated": "2026-09-11"},
        {
            "memory_key": "copied",
            "excerpt": _OLD,
            "stated": "2026-09-14",
            "source_class": "imported",
        },
    ]
    assert out.next == f"{older_notes.LEAD} {older_notes.OWN}" and len(reads) == 1


async def test_an_excerpt_is_the_note_s_own_text_on_one_line_clipped(monkeypatch) -> None:
    quoted = '"Deploy Friday" is now called "Deploy Monday"'
    values = [quoted, "first line\n  second", "x" * 200]
    rows = [_stored(f"k{i}", value=json.dumps(v)) for i, v in enumerate(values)]
    _save(monkeypatch, rows)
    out = await write_mod.handle_memory_set_op(_input())
    assert [n.excerpt for n in out.older] == [quoted, "first line second", "x" * 159 + "…"]


async def test_a_save_with_no_note_near_it_answers_as_before(monkeypatch) -> None:
    _, reads = _save(monkeypatch, [])
    out = await write_mod.handle_memory_set_op(_input())
    assert "older" not in out.model_dump() and out.next == "" and reads == []


async def test_only_the_wire_handler_asks_for_the_list(monkeypatch) -> None:
    # What memory.pin, memory.move, a bulk entry and the curator call.
    _, reads = _save(monkeypatch, [_stored()])
    out = await write_mod.handle_memory_set(_input())
    assert out.older == [] and out.next == "" and reads == []


async def test_the_restatement_probe_leaves_the_candidates_as_the_verdict_noted_them(
    monkeypatch,
) -> None:
    _save(monkeypatch, [_stored()])

    async def probe(*_: Any) -> None:
        read = {"org": "test", "ns": "personal", "max_dist": -1.0}
        monkeypatch.setattr(cf, "peer_candidates", farther)
        await cf.nearest_peer_rows(_CH(), read, write_scope=("everywhere",))

    async def farther(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [_stored("another") | {"dist": 0.5}]

    monkeypatch.setattr(restates, "after_set", probe)
    out = await write_mod.handle_memory_set_op(_input())
    assert [n.memory_key for n in out.older] == ["access"]


@pytest.mark.parametrize(
    ("actors", "words"),
    [
        (["me"], [older_notes.LEAD, older_notes.OWN]),
        (["ann"], [older_notes.LEAD, older_notes.OTHERS]),
        (["me", "ann"], [older_notes.LEAD, older_notes.OWN, older_notes.OTHERS]),
    ],
)
async def test_next_says_what_to_do_with_the_notes_listed(monkeypatch, actors, words) -> None:
    _save(monkeypatch, [_stored(actor, actor=actor) for actor in actors])
    monkeypatch.setattr(older_notes, "others_writer", lambda actor: "" if actor == "me" else actor)
    out = await write_mod.handle_memory_set_op(_input())
    assert out.next == " ".join(words)
    assert [n.by for n in out.older] == ["" if a == "me" else a for a in actors]


@pytest.mark.parametrize("failure", ["raises", "no_slot", "slow"])
async def test_a_read_that_fails_leaves_the_save_as_it_was(monkeypatch, failure: str) -> None:
    ch, _ = _save(monkeypatch, [_stored()])
    if failure == "no_slot":
        monkeypatch.setattr(older_notes, "pool_has_room", lambda _: False)
    else:

        async def read(_keys: Any, **_: Any) -> Any:
            if failure == "slow":
                await asyncio.Event().wait()
            raise ConnectionError

        monkeypatch.setattr(older_notes, "memory_rows_by_identity_keys", read)
        monkeypatch.setattr(older_notes, "READ_S", 0.01)
    out = await write_mod.handle_memory_set_op(_input())
    assert [t for t, _ in ch.inserts] == ["loom.memory", "loom.memory_embeddings"]
    assert (out.status, out.older, out.next) == ("active", [], "")
    error = {"raises": "ConnectionError", "no_slot": "NoRoom", "slow": "TimeoutError"}[failure]
    assert out.degraded == [f"memory.set: older_unread ({error})"]


# --- when there is no list ---------------------------------------------------


def _over(transport: str, **sent: Any) -> MemorySetInput:
    args = _input().model_dump(exclude={"wait_for_verdict"}, exclude_unset=True) | sent
    return MemorySetInput.model_validate(
        mcp_default_arguments("memory.set", args) if transport == "mcp" else args
    )


def test_every_call_over_mcp_asks_for_the_list_and_one_over_http_only_when_it_waits() -> None:
    assert older_notes.wanted(_over("mcp"))
    assert not older_notes.wanted(_over("mcp", wait_for_verdict=False))
    assert not older_notes.wanted(_over("http"))
    assert older_notes.wanted(_over("http", wait_for_verdict=True))


@pytest.mark.parametrize(
    "sent",
    [
        {"private": True},
        {"dry_run": True},
        {"proposed": True},
        {"memory_type": "episodic"},
        {"memory_type": "decision"},
        {"value": {"access": "none"}},
    ],
)
def test_a_save_of_another_kind_asks_for_none(sent: dict[str, Any]) -> None:
    assert older_notes.wanted(_input()) and not older_notes.wanted(_input(**sent))


@pytest.mark.parametrize(
    ("setting", "value"),
    [("memory_set_older_max", 0), ("policy_mode", "shadow"), ("policy_mode", "enforce")],
)
def test_a_setting_that_rules_the_list_out(monkeypatch, setting: str, value: Any) -> None:
    monkeypatch.setattr(settings, setting, value)
    assert not older_notes.wanted(_input())


def test_a_caller_that_may_not_be_shown_the_list_asks_for_none(monkeypatch) -> None:
    from server.auth.jwt import AuthInfo

    person = AuthInfo(
        subject="ann@example.com",
        org="test",
        roles=["writer"],
        namespaces=["*"],
        is_service_account=False,
    )
    monkeypatch.setattr(older_notes, "current_auth", lambda: person)
    for required, bot, wanted in (
        ("off", "b", True),
        ("bots", "", True),
        ("bots", "b", False),
        ("all", "", False),
    ):
        monkeypatch.setattr(settings, "audit_reads_required", required)
        monkeypatch.setattr("server.auth.agents.bot_of", lambda _, bot=bot: bot)
        assert older_notes.wanted(_input()) is wanted, (required, bot)
    monkeypatch.setattr(settings, "audit_reads_required", "off")
    monkeypatch.setattr(older_notes.audience, "narrowed", lambda: True)
    assert not older_notes.wanted(_input())


@pytest.mark.parametrize(
    ("answer", "row"),
    [
        ({"next": "verdict=conflict"}, {}),
        ({"conflict_verdict": "conflict"}, {}),
        ({"conflict_verdict": "duplicate", "status": "duplicate"}, {}),
        ({"status": "conflicted"}, {}),
        ({"status": "proposed"}, {}),
        ({"noop": True}, None),  # a merge stores no row
        ({}, {"namespace": "personal~derived"}),
        ({}, {"memory_type": "decision"}),
        ({}, {"source_class": "imported"}),
        ({}, {"source_class": "derived"}),
        ({}, {"valid_to": _NOW - timedelta(days=1)}),
        ({}, {"tags": ["decision:proposed"]}),
    ],
)
async def test_an_answer_that_is_no_plain_save_reads_nothing(monkeypatch, answer, row) -> None:
    reads = _keyed(monkeypatch, [_stored()])
    near = _near([_stored()])

    async def beside(answer: dict[str, Any], row: dict[str, Any] | None) -> MemorySetOutput:
        out = MemorySetOutput(
            **{"version": 1, "conflict_verdict": "clear", "status": "active"} | answer
        )
        out._row = {} if row is None else _stored("release_day") | _NEW | row
        return await older_notes.beside(_input(), out, near)

    assert (await beside({}, {})).older and len(reads) == 1
    kept = await beside(answer, row)
    assert kept.older == [] and kept.next == answer.get("next", "") and len(reads) == 1
