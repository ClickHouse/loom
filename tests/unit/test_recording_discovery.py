"""A `recording` source read by scope: its sync turns walk month windows of named users,
newest first and window-major, survive refused page tokens and rate limits at the last
listed user, pause with every source of their store account and app on a rate limit,
count users the store no longer knows, and record their progress; and the stall gauge
reads that progress. Over the in-memory registry and documents of
test_knowledge_source_sync and a meeting store answered by a mock transport
(tests/fixtures/recording_store.py)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import unquote

import httpx
import pytest

from server.clients import recording
from server.core.secrets_at_rest import seal
from server.knowledge.app import (
    recording_discovery,
    recording_summaries,
    source_sync,
    source_sync_recording,
)
from server.knowledge.domain import media, recording_scope
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings
from tests.fixtures.recording_store import RecordingStore
from tests.unit.test_knowledge_source_recordings import (
    MEETING_TRANSCRIPT_SCOPE,
    _counted_fetches,
    _transcribing,
)
from tests.unit.test_knowledge_source_sync import (  # noqa: F401
    NS,
    ORG,
    _detail,
    _suite_holds,
    _World,
    world,
)
from tests.unit.upstream_budget_fake import FakeBudgets

NAME = "team-calls"
SOURCE_ID = "id-team-calls"
USERS = ["ada@example.com", "grace@example.com", "alan@example.com"]
ZOOM_KEY = json.dumps({"account_id": "acc", "client_id": "zc", "client_secret": "zs"})
# The users in the order a walk reads them, and their keys.
WALK = recording_scope.walk_order(SOURCE_ID, USERS, frozenset())
ORDER = [user for _, user in WALK]
KEYS = [key for key, _ in WALK]


def _scoped(**config: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG,
        namespace=NS,
        name=NAME,
        kind="recording",
        source_id=SOURCE_ID,
        config={"provider": "zoom", "scope": "users", "users": USERS, "backfill_days": 90} | config,
        credential_enc=seal("knowledge_sources.credential", ZOOM_KEY),
    )


def _days_ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _written(world: _World) -> list[str]:  # noqa: F811
    return sorted(d["metadata"]["ingested_from"] for d in world.docs.values())


def _cursor(world: _World) -> recording_scope.WindowCursor:  # noqa: F811
    cursor = recording_scope.decoded(_detail(world, NAME)["window_cursor"])
    assert cursor is not None
    return cursor


@pytest.fixture
def store(world: _World, monkeypatch: pytest.MonkeyPatch) -> RecordingStore:  # noqa: F811
    s = RecordingStore()
    for n, email in enumerate(USERS):
        s.add_user(f"u-{n}", email)
    client = httpx.AsyncClient(transport=httpx.MockTransport(s.answer))
    monkeypatch.setattr(recording, "get_client", lambda: client)
    return s


def _cut_after(monkeypatch: pytest.MonkeyPatch, listings: int, store: RecordingStore) -> None:
    """The pass bound is reached once the store answered `listings` recordings listings."""
    real = source_sync.Pass.cut_by

    def cut_by(self: source_sync.Pass) -> str:
        return source_sync.CUT_TIME if len(store.listings()) >= listings else real(self)

    monkeypatch.setattr(source_sync.Pass, "cut_by", cut_by)


# the walk


def test_a_first_full_listing_walks_month_windows_newest_first_for_every_user(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    """Every completed transcript of the three users in 90 days is written; each
    listing spans at most 30 days, every user is listed in a window before the next older
    one, and no window reaches past the backfill."""
    world.sources = [_scoped()]
    for n, email in enumerate(USERS):
        for days in (2 + n, 40 + n, 70 + n, 120):
            store.add_meeting(email, store.meeting(f"m-{n}-{days}", _days_ago(days)))
    asyncio.run(source_sync.run_sync())
    assert _written(world) == sorted(
        f"m-{n}-{d}" for n in range(3) for d in (2 + n, 40 + n, 70 + n)
    )
    listed = store.listings()
    spans = [(date.fromisoformat(a), date.fromisoformat(b)) for _, a, b, _ in listed]
    assert all((b - a).days + 1 <= recording_scope.WINDOW_DAYS for a, b in spans)
    windows = list(dict.fromkeys(spans))
    assert windows == sorted(windows, reverse=True) and len(windows) == 3
    assert [user for user, *_ in listed] == ORDER * 3
    today = datetime.now(UTC).date()
    assert (windows[0][1], windows[-1][0]) == (today, today - timedelta(days=89))
    detail = _detail(world, NAME)
    # Incremental now: its window runs from two days before the walk's start to today.
    assert (detail["status"], detail["days_listed"], detail["days_total"]) == ("ok", 0, 3)
    assert recording_scope.window_shown(detail["window_cursor"])["window_phase"] == "incremental"
    # Every listed meeting is seen, and the stamp is the newest listed start.
    listed = [m["start_time"] for ms in store.meetings.values() for m in ms]
    assert detail["documents_seen"] == 9
    assert world.states[NAME]["state_value"] == max(listed)


def test_a_quiet_turn_sends_the_stated_number_of_requests(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    """A quiet incremental turn of three users sends one token exchange and one
    listing per user (tests/unit/source_quiet_turns.py), and one new meeting adds only its
    transcript download under a credential without a participant scope."""
    from tests.unit.source_quiet_turns import by_name

    world.sources = [_scoped()]
    store.add_meeting(ORDER[0], store.meeting("m-old", _days_ago(10)))
    asyncio.run(source_sync.run_sync())
    store.requests.clear()
    world.upserts.clear()
    quiet = asyncio.run(source_sync.run_sync())
    assert (quiet.changed, quiet.removed, world.upserts) == (0, 0, [])
    assert len(store.requests) == by_name("recording_users").requests == 4
    store.add_meeting(ORDER[1], store.meeting("m-new", _days_ago(0.1)))
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert len(store.requests) == 5 and store.downloads() == [
        "https://files.zoom.us/rec/download/m-new"
    ]


def test_excluded_users_are_never_listed_and_a_meeting_of_two_users_is_written_once(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    world.sources = [_scoped(exclude_users=[ORDER[2]], backfill_days=30)]
    shared = store.meeting("m-shared", _days_ago(3))
    store.add_meeting(ORDER[0], shared)
    store.add_meeting(ORDER[1], shared)
    store.add_meeting(ORDER[2], store.meeting("m-excluded", _days_ago(3)))
    asyncio.run(source_sync.run_sync())
    assert _written(world) == ["m-shared"] and len(world.upserts) == 1
    assert {user for user, *_ in store.listings()} == {ORDER[0], ORDER[1]}
    assert _detail(world, NAME)["users_total"] == 2


# refusals


def test_a_refused_page_token_walks_the_window_again_and_writes_each_meeting_once(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    """The window is walked again from its first page in the same turn; no state
    holds a page token the store issued."""
    store.page_size = 1
    world.sources = [_scoped(backfill_days=30)]
    for k in range(3):
        store.add_meeting(ORDER[1], store.meeting(f"m-{k}", _days_ago(3 + k)))
    store.expire[ORDER[1]] = 1
    asyncio.run(source_sync.run_sync())
    assert _written(world) == ["m-0", "m-1", "m-2"] and len(world.upserts) == 3
    detail = _detail(world, NAME)
    assert (detail["status"], detail["page_token_expired"]) == ("ok", 1)
    held = json.dumps(world.states)
    assert store.tokens and not any(token in held for token in store.tokens)


def test_four_refused_page_tokens_end_the_turn_at_the_last_listed_user(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    store.page_size = 1
    world.sources = [_scoped(backfill_days=30)]
    for k in range(2):
        store.add_meeting(ORDER[1], store.meeting(f"m-{k}", _days_ago(3 + k)))
    store.expire[ORDER[1]] = recording_scope.PAGE_RESTARTS + 1
    asyncio.run(source_sync.run_sync())
    detail = _detail(world, NAME)
    assert detail["status"] == "page_token_expired"
    assert detail["error"] == recording_discovery.PAGE_TOKEN_TEXT
    assert detail["page_token_expired"] == recording_scope.PAGE_RESTARTS
    assert (_cursor(world).window, _cursor(world).user_key) == (0, KEYS[0])
    assert _written(world) == []


def test_a_rate_limit_ends_the_turn_at_the_last_listed_user_and_the_next_turn_resumes_there(
    world: _World,  # noqa: F811
    store: RecordingStore,
    upstream_budgets: FakeBudgets,
) -> None:
    """A 429 on the third user of the second window keeps the position after the
    second user of that window, writes and retires nothing more, and the next turn first
    lists the third user of the second window."""
    world.sources = [_scoped()]
    for n, email in enumerate(USERS):
        store.add_meeting(email, store.meeting(f"m-{n}", _days_ago(35)))
    second_window = (datetime.now(UTC).date() - timedelta(days=59)).isoformat()
    store.rate_limited.add((ORDER[2], second_window))
    first = asyncio.run(source_sync.run_sync())
    detail = _detail(world, NAME)
    assert detail["status"] == "rate_limited" and first.removed == 0
    assert (_cursor(world).window, _cursor(world).user_key) == (1, KEYS[1])
    assert _written(world) == sorted(f"m-{USERS.index(user)}" for user in ORDER[:2])
    paused = datetime.fromisoformat(detail["paused_until"]).timestamp()
    assert paused == pytest.approx(upstream_budgets.now + store.retry_after_s, abs=2)
    store.rate_limited.clear()
    store.requests.clear()
    upstream_budgets.now += store.retry_after_s + 1
    asyncio.run(source_sync.run_sync())
    assert store.listings()[0][:2] == (ORDER[2], second_window)
    assert _detail(world, NAME)["status"] == "ok"
    assert _written(world) == ["m-0", "m-1", "m-2"]


def _on_account(name: str, users: list[str], **key: str) -> KnowledgeSource:
    """Another source read by scope, on ZOOM_KEY's store account and app with `key`'s
    changes."""
    credential = json.dumps(json.loads(ZOOM_KEY) | key)
    return dataclasses.replace(
        _scoped(users=users, backfill_days=30),
        name=name,
        source_id=f"id-{name}",
        credential_enc=seal("knowledge_sources.credential", credential),
    )


def test_a_rate_limit_pauses_every_source_on_the_same_store_account_and_app(
    world: _World,  # noqa: F811
    store: RecordingStore,
    upstream_budgets: FakeBudgets,
) -> None:
    """A 429 one source meets pauses the budget of its store account and app: a source on
    the same account and app with its own secret then ends its turn rate_limited without
    one request to the store's API, and a source on another app is not refused."""
    store.add_user("u-sam", "sam@example.com")
    store.add_user("u-kim", "kim@example.com")
    first = _scoped(backfill_days=30)
    same_app = _on_account("sales-calls", ["sam@example.com"], client_secret="another")
    other_app = _on_account("ops-calls", ["kim@example.com"], client_id="zc-2")
    window = (datetime.now(UTC).date() - timedelta(days=29)).isoformat()
    store.rate_limited.add((ORDER[0], window))
    world.sources = [first]
    asyncio.run(source_sync.run_sync())
    assert _detail(world, NAME)["status"] == "rate_limited"
    store.requests.clear()
    world.sources = [same_app, other_app]
    asyncio.run(source_sync.run_sync())
    held = _detail(world, "sales-calls")
    assert held["status"] == "rate_limited"
    paused = datetime.fromisoformat(held["paused_until"]).timestamp()
    assert paused == pytest.approx(upstream_budgets.now + store.retry_after_s, abs=2)
    assert _detail(world, "ops-calls")["status"] == "ok"
    asked = [unquote(r.url.path) for r in store.requests if r.url.host == "api.zoom.us"]
    assert asked == ["/v2/users/kim@example.com/recordings"]


def test_a_user_the_store_no_longer_knows_is_counted_once_and_keeps_their_copies(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    """A 404 on a user's listing counts them in `users_not_found` once a full listing, by
    key, asks for them in no later window, and their stored copies stay; the next full
    listing asks once more."""
    world.sources = [_scoped(backfill_days=30)]
    for email in USERS:
        store.add_meeting(email, store.meeting(f"m-{email.split('@')[0]}", _days_ago(3)))
    asyncio.run(source_sync.run_sync())
    before = _written(world)
    store.gone.add(ORDER[1])
    store.requests.clear()
    asyncio.run(source_sync.run_sync(full=True))
    detail = _detail(world, NAME)
    assert (detail["status"], detail["users_not_found"]) == ("ok", 1)
    assert detail["users_gone"] == [KEYS[1]]
    assert not any("@" in key for key in detail["users_gone"])
    assert [user for user, *_ in store.listings()].count(ORDER[1]) == 1
    assert _written(world) == before
    # Incremental turns ask nothing of the user and still count them.
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert ORDER[1] not in [user for user, *_ in store.listings()]
    assert _detail(world, NAME)["users_not_found"] == 1
    # The next full listing asks once more.
    store.gone.clear()
    asyncio.run(source_sync.run_sync(full=True))
    assert _detail(world, NAME)["users_not_found"] == 0


def test_a_user_gone_in_the_first_window_is_not_asked_in_the_later_ones(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    world.sources = [_scoped()]
    store.gone.add(ORDER[1])
    asyncio.run(source_sync.run_sync())
    assert [user for user, *_ in store.listings()] == [ORDER[0], ORDER[1], ORDER[2]] + [
        ORDER[0],
        ORDER[2],
    ] * 2
    assert _detail(world, NAME)["users_not_found"] == 1


# an account


def _account(**config: Any) -> KnowledgeSource:
    return dataclasses.replace(
        _scoped(),
        config={"provider": "zoom", "scope": "account", "audience": "namespace"} | config,
    )


def _staff(store: RecordingStore, n: int) -> list[str]:
    """`n` more active users of the account, by store user id."""
    ids = [f"s-{k}" for k in range(n)]
    for k, user in enumerate(ids):
        store.add_user(user, f"staff{k}@example.com")
    return ids


@pytest.mark.parametrize("total", [True, False], ids=["total", "no-total"])
def test_an_account_over_the_bound_ends_the_turn_before_any_listing_and_keeps_its_place(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
    total: bool,
) -> None:
    """An account of 14 active users against a bound of 10 lists no meeting, writes and
    retires nothing and keeps its cursor: the store's total answers in one users request,
    and without one the listing stops once 11 users were read."""
    world.sources = [_account()]
    store.add_meeting("u-0", store.meeting("m-kept", _days_ago(3)))
    asyncio.run(source_sync.run_sync())
    assert _written(world) == ["m-kept"]
    cursor = _detail(world, NAME)["window_cursor"]
    _staff(store, 11)
    store.add_meeting("u-1", store.meeting("m-new", _days_ago(1)))
    store.page_size, store.answers_total = 1, total
    monkeypatch.setattr(settings, "knowledge_recording_account_max_users", 10)
    store.requests.clear()
    world.upserts.clear()
    out = asyncio.run(source_sync.run_sync(full=True))
    assert store.listings() == [] and world.upserts == [] and store.downloads() == []
    assert (out.changed, out.removed) == (0, 0) and _written(world) == ["m-kept"]
    assert len(store.user_listings()) == (1 if total else 11)
    detail = _detail(world, NAME)
    assert detail["status"] == "too_many_users"
    assert "more than 10 active users" in detail["error"]
    assert "knowledge_recording_account_max_users" in detail["error"]
    assert detail["window_cursor"] == cursor


def test_an_account_whose_credential_cannot_list_its_users_names_the_scope(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    """Fails when the turn asks the store for the account's users without the scope that
    lists them, whose 403 names no scope, or lists, writes or retires anything."""
    world.sources = [_account()]
    store.add_meeting("u-0", store.meeting("m-kept", _days_ago(3)))
    asyncio.run(source_sync.run_sync())
    cursor = _detail(world, NAME)["window_cursor"]
    store.scopes = " ".join(s for s in store.scopes.split() if s not in recording.USER_LIST_SCOPES)
    store.requests.clear()
    world.upserts.clear()
    out = asyncio.run(source_sync.run_sync(full=True))
    assert store.user_listings() == [] and store.listings() == [] and world.upserts == []
    assert (out.changed, out.removed) == (0, 0) and _written(world) == ["m-kept"]
    detail = _detail(world, NAME)
    assert detail["status"] == "credential_invalid"
    assert detail["error"] == recording_scope.USERS_SCOPE_TEXT.format(
        scope=recording.USER_LIST_SCOPES[0]
    )
    assert detail["window_cursor"] == cursor


def test_an_account_over_the_bound_sweeps_no_summary_and_adds_no_link(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The turn ends at the bound: neither the sweep of orphaned summaries, which retires
    copies, nor the links leg, which asks the store and writes maps, runs after it."""
    ran: list[str] = []

    async def _links_on(*_: Any) -> tuple[bool, bool]:
        return True, False  # links on, not following the store

    async def _links_first(*_: Any) -> dict[str, Any]:
        return {"applied": False, "stored": True, "cursor": ""}

    def _spy(name: str, answer: Any) -> Any:
        async def _call(*_: Any, **__: Any) -> Any:
            ran.append(name)
            return answer

        return _call

    monkeypatch.setattr(source_sync_recording, "_switches", _links_on)
    monkeypatch.setattr(source_sync_recording, "_links_first", _links_first)
    monkeypatch.setattr(recording_summaries, "sweep", _spy("sweep", None))
    monkeypatch.setattr(source_sync_recording, "_links_on_leg", _spy("links", {}))
    world.sources = [_account()]
    asyncio.run(source_sync.run_sync())
    assert ran == ["sweep", "links"]  # a turn under the bound runs both
    ran.clear()
    monkeypatch.setattr(settings, "knowledge_recording_account_max_users", 2)
    asyncio.run(source_sync.run_sync(full=True))
    assert _detail(world, NAME)["status"] == "too_many_users" and ran == []


def test_an_account_at_the_bound_is_walked_by_store_user_id(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    staff = _staff(store, 7)
    monkeypatch.setattr(settings, "knowledge_recording_account_max_users", 10)
    world.sources = [_account(backfill_days=30)]
    store.add_meeting("s-0", store.meeting("m-staff", _days_ago(2)))
    asyncio.run(source_sync.run_sync())
    assert _written(world) == ["m-staff"]
    listed = [user for user, *_ in store.listings()]
    walked = [
        u
        for _, u in recording_scope.walk_order(
            SOURCE_ID, ["u-0", "u-1", "u-2", *staff], frozenset()
        )
    ]
    assert listed == walked
    detail = _detail(world, NAME)
    assert (detail["status"], detail["users_total"]) == ("ok", 10)


def test_an_account_leaves_out_the_users_it_excludes_by_email_or_by_id(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    world.sources = [_account(exclude_users=[USERS[0].upper(), "u-1"], backfill_days=30)]
    for n in range(3):
        store.add_meeting(f"u-{n}", store.meeting(f"m-{n}", _days_ago(3)))
    asyncio.run(source_sync.run_sync())
    assert {user for user, *_ in store.listings()} == {"u-2"}
    assert _written(world) == ["m-2"]
    assert _detail(world, NAME)["users_total"] == 1


def test_an_inactive_user_is_not_read_and_an_account_turn_cut_by_the_pass_bound_goes_on(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store.add_user("u-away", "away@example.com", status="inactive")
    world.sources = [_account(backfill_days=90)]
    order = [
        u for _, u in recording_scope.walk_order(SOURCE_ID, ["u-0", "u-1", "u-2"], frozenset())
    ]
    uncut = source_sync.Pass.cut_by
    _cut_after(monkeypatch, 4, store)  # the first window, then the first user of the second
    asyncio.run(source_sync.run_sync())
    detail = _detail(world, NAME)
    assert (detail["users_walked"], detail["users_total"]) == (1, 3)
    monkeypatch.setattr(source_sync.Pass, "cut_by", uncut)
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert store.listings()[0][0] == order[1]
    assert "u-away" not in {user for user, *_ in store.listings()}


# progress and position


def test_a_turn_cut_by_the_pass_bound_records_its_progress_and_the_next_goes_on(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.sources = [_scoped()]
    uncut = source_sync.Pass.cut_by
    _cut_after(monkeypatch, 4, store)  # the first window, then the first user of the second
    asyncio.run(source_sync.run_sync())
    detail = _detail(world, NAME)
    shown = recording_scope.window_shown(detail["window_cursor"])
    assert shown["window_phase"] == "backfill"
    assert (detail["days_listed"], detail["days_total"]) == (30, 90)
    assert (detail["users_walked"], detail["users_total"]) == (1, 3)
    monkeypatch.setattr(source_sync.Pass, "cut_by", uncut)
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert store.listings()[0][0] == ORDER[1]


def test_a_changed_config_starts_a_full_listing_once(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    world.sources = [_scoped(backfill_days=30)]
    asyncio.run(source_sync.run_sync())
    assert _cursor(world).phase == "incremental"
    world.sources = [_scoped(backfill_days=60)]
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert len(store.listings()) == 2 * len(USERS)  # two windows of the new backfill
    detail = _detail(world, NAME)
    assert detail["config_sha256"] == recording_scope.config_sha256(
        recording_scope.parse(_scoped(backfill_days=60).config)[0]
    )
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert len(store.listings()) == len(USERS)  # incremental again


def test_a_config_changed_during_a_full_walk_starts_it_again_once(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A walk stopped inside a window and a changed `users`: the next turn walks a full
    listing from its newest window and its first user, under the new config's digest, and
    the turn after it goes on with that walk."""
    world.sources = [_scoped()]
    _cut_after(monkeypatch, 4, store)  # the first window, then the first user of the second
    asyncio.run(source_sync.run_sync())
    assert (_cursor(world).phase, _cursor(world).window, _cursor(world).user_key) == (
        "full",
        1,
        KEYS[0],
    )
    changed = _scoped(users=USERS[:2])
    world.sources = [changed]
    store.requests.clear()
    _cut_after(monkeypatch, 1, store)  # the new walk's first user
    asyncio.run(source_sync.run_sync())
    first = recording_scope.walk_order(SOURCE_ID, USERS[:2], frozenset())[0]
    today = datetime.now(UTC).date().isoformat()
    assert [(user, b) for user, _, b, _ in store.listings()] == [(first[1], today)]
    cursor = _cursor(world)
    assert (cursor.phase, cursor.window, cursor.user_key, cursor.listed_to) == (
        "full",
        0,
        first[0],
        None,
    )
    digest = recording_scope.config_sha256(recording_scope.parse(changed.config)[0])
    assert _detail(world, NAME)["config_sha256"] == digest
    store.requests.clear()
    _cut_after(monkeypatch, 1, store)
    asyncio.run(source_sync.run_sync())
    assert (_cursor(world).window, _cursor(world).user_key) == (1, "")


def test_a_source_moved_to_meeting_ids_keeps_no_walk_once_its_turn_ends(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    """A source moved to meeting ids while a turn of its scope ran, which writes its walk
    back when it ends, holds none of the walk once a turn of its ids ends."""
    world.sources = [_scoped()]
    asyncio.run(source_sync.run_sync())
    assert set(recording_scope.WALK_KEYS) <= set(_detail(world, NAME))
    ids = {"provider": "zoom", "ids": ["84512345678"]}
    world.sources = [dataclasses.replace(world.sources[0], config=ids)]
    asyncio.run(source_sync.run_sync())
    assert not set(recording_scope.WALK_KEYS) & set(_detail(world, NAME))


def test_a_source_paused_past_a_window_lists_in_full(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    world.sources = [_scoped()]
    asyncio.run(source_sync.run_sync())
    old = datetime.now(UTC) - timedelta(days=40)
    cursor = recording_scope.WindowCursor("incremental", old, 0, "", old)
    state = world.states[NAME]
    detail = json.loads(state["detail"]) | {"window_cursor": cursor.encoded()}
    world.states[NAME] = {**state, "detail": json.dumps(detail)}
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert len(store.listings()) == 3 * len(USERS)


# A meeting whose transcript does not read answers 5xx, the upstream's failure: the turn's
# end asks the upstream once (`dependency_checks.down`), and its probe lists the first
# user's newest window.
PROBE = 1


def _with_detail(world: _World, **changes: Any) -> None:  # noqa: F811
    """The source's stored sync state with `changes` merged into its detail."""
    state = world.states[NAME]
    world.states[NAME] = {**state, "detail": json.dumps(json.loads(state["detail"]) | changes)}


def test_a_full_walk_whose_last_turn_ends_short_is_not_walked_again(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    """A meeting whose transcript does not read leaves the walk's last turn incomplete, and
    the full request it served standing; the walk records its full listing all the same,
    so the next turn lists incrementally. A request made after the walk began asks for
    another."""
    world.sources = [_scoped()]
    store.add_meeting(ORDER[0], store.meeting("m-broken", _days_ago(3)))
    store.broken.add("m-broken")
    asyncio.run(source_sync.run_sync(full=True))
    detail = _detail(world, NAME)
    assert (detail["status"], detail["full"]) == ("failed", True)
    assert _cursor(world).phase == "incremental"
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert len(store.listings()) == len(USERS)  # one incremental window, not window 0 again
    _with_detail(world, full=True, requested_at=datetime.now(UTC).isoformat())
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert len(store.listings()) == 3 * len(USERS) + PROBE


def test_a_full_sync_asked_for_after_a_walk_ended_short_starts_another(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    """A full sync asked for once a walk's last turn ended short, the request that walk
    served still recorded, is recorded in its place and walks every window again at the
    next turn."""
    world.sources = [_scoped()]
    store.add_meeting(ORDER[0], store.meeting("m-broken", _days_ago(3)))
    store.broken.add("m-broken")
    asyncio.run(source_sync.run_sync(full=True))
    served = _detail(world, NAME)["requested_at"]
    assert _cursor(world).phase == "incremental"
    store.requests.clear()
    asyncio.run(source_sync.run_sync(full=True))
    assert len(store.listings()) == 3 * len(USERS) + PROBE
    assert _detail(world, NAME)["requested_at"] != served


@pytest.mark.parametrize("short", [False, True], ids=["complete", "short"])
def test_a_full_sync_asked_for_during_a_walk_is_served_by_the_next_however_the_walk_ends(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
    short: bool,
) -> None:
    """A full sync asked for after a walk began lets that walk finish where it stood, and
    the turn that finishes it, complete or short of complete, starts the next walk, which
    lists every window from the newest; the turn after that walk lists incrementally."""
    world.sources = [_scoped()]
    uncut = source_sync.Pass.cut_by
    _cut_after(monkeypatch, 4, store)  # the first window, then the first user of the second
    asyncio.run(source_sync.run_sync())
    began = _cursor(world).started_at
    _with_detail(world, full=True, requested_at=datetime.now(UTC).isoformat())
    monkeypatch.setattr(source_sync.Pass, "cut_by", uncut)
    if short:
        store.add_meeting(ORDER[0], store.meeting("m-broken", _days_ago(70)))
        store.broken.add("m-broken")
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    second = (datetime.now(UTC).date() - timedelta(days=30)).isoformat()
    assert [(user, to) for user, _, to, _ in store.listings()[:2]] == [
        (ORDER[1], second),
        (ORDER[2], second),
    ]
    # The rest of the second, then the third.
    assert len(store.listings()) == 2 + len(USERS) + (PROBE if short else 0)
    cursor = _cursor(world)
    assert (cursor.phase, cursor.window, cursor.user_key) == ("full", 0, "")
    assert cursor.started_at > began
    assert _detail(world, NAME)["status"] == ("failed" if short else "ok")
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    today = datetime.now(UTC).date().isoformat()
    assert store.listings()[0][2] == today
    assert len(store.listings()) == 3 * len(USERS) + (PROBE if short else 0)
    assert _cursor(world).phase == "incremental"
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert len(store.listings()) == len(USERS)  # one incremental window, not a third walk


def test_full_syncs_asked_for_again_and_again_during_a_walk_let_it_reach_its_oldest_window(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full syncs asked for while a walk runs never start it again: the first is recorded
    and the next ones wait with it, the walk lists on to its oldest window, and the turn
    that ends it starts one more walk for them all, after which listings are incremental."""
    world.sources = [_scoped()]
    uncut = source_sync.Pass.cut_by
    _cut_after(monkeypatch, 4, store)  # the first window, then the first user of the second
    asyncio.run(source_sync.run_sync())
    began = _cursor(world).started_at
    second = (datetime.now(UTC).date() - timedelta(days=30)).isoformat()
    asked = ""
    for user in ORDER[1:]:
        store.requests.clear()
        _cut_after(monkeypatch, 1, store)
        asyncio.run(source_sync.run_sync(full=True))
        assert [(u, to) for u, _, to, _ in store.listings()] == [(user, second)]
        assert _cursor(world).started_at == began
        asked = asked or _detail(world, NAME)["requested_at"]
        assert _detail(world, NAME)["requested_at"] == asked
    monkeypatch.setattr(source_sync.Pass, "cut_by", uncut)
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    oldest = (datetime.now(UTC).date() - timedelta(days=89)).isoformat()
    assert [(u, start) for u, start, _, _ in store.listings()] == [(u, oldest) for u in ORDER]
    cursor, detail = _cursor(world), _detail(world, NAME)
    assert (cursor.phase, cursor.window, cursor.user_key) == ("full", 0, "")
    assert cursor.started_at > began and "requested_at" not in detail
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert len(store.listings()) == 3 * len(USERS)
    assert _cursor(world).phase == "incremental"
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert len(store.listings()) == len(USERS)  # one incremental window, not another walk


def test_a_walk_longer_than_the_full_interval_whose_last_turn_ends_short_is_not_walked_again(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    """A walk that began more than a full interval ago records its full listing when it
    ends, also when its last turn ends short, so the next turn lists incrementally."""
    world.sources = [_scoped()]
    asyncio.run(source_sync.run_sync())
    interval = timedelta(seconds=int(settings.knowledge_source_sync_full_interval_seconds))
    began = datetime.now(UTC) - interval - timedelta(hours=1)
    # The walk has its oldest window left, where a meeting's transcript does not read.
    _with_detail(
        world, window_cursor=recording_scope.WindowCursor("full", began, 2, "", None).encoded()
    )
    store.add_meeting(ORDER[0], store.meeting("m-broken", _days_ago(70)))
    store.broken.add("m-broken")
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert len(store.listings()) == len(USERS) + PROBE
    assert (_detail(world, NAME)["status"], _cursor(world).phase) == ("failed", "incremental")
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert len(store.listings()) == len(USERS)  # one incremental window, not a new walk


def test_a_walk_completed_in_a_later_turn_keeps_what_its_earlier_turns_held(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A meeting a required regression suite held in the walk's first turn stays recorded
    when a later turn completes the walk: that turn saw only the windows left, so the pass
    does not read it as a full listing that no longer lists the meeting."""
    uri = f"https://api.zoom.us/v2/meetings/{recording.uuid_path('m-held')}/recordings"
    _suite_holds(world, monkeypatch, uri)
    world.sources = [_scoped()]
    store.add_meeting(ORDER[0], store.meeting("m-held", _days_ago(3)))
    uncut = source_sync.Pass.cut_by
    _cut_after(monkeypatch, 4, store)  # the first window, then the first user of the second
    asyncio.run(source_sync.run_sync())
    assert "m-held" in _detail(world, NAME)["checks_held"]
    monkeypatch.setattr(source_sync.Pass, "cut_by", uncut)
    asyncio.run(source_sync.run_sync())
    assert _cursor(world).phase == "incremental"
    assert "m-held" in _detail(world, NAME)["checks_held"]


def test_an_incremental_listing_resumed_days_later_lists_to_the_day_it_started(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    """The users an incremental listing reaches in a later turn are listed to the day it
    started, and the next listing reaches back from that start, so no meeting of the users
    listed before the gap goes unlisted."""
    world.sources = [_scoped()]
    asyncio.run(source_sync.run_sync())
    started = datetime.now(UTC) - timedelta(days=5)
    listed_to = started - timedelta(days=1)
    cursor = recording_scope.WindowCursor("incremental", started, 0, KEYS[0], listed_to)
    _with_detail(world, window_cursor=cursor.encoded())
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    settle = timedelta(seconds=recording_scope.SETTLE_S)
    first = (listed_to - settle).date().isoformat()
    assert [(user, a, b) for user, a, b, _ in store.listings()] == [
        (user, first, started.date().isoformat()) for user in ORDER[1:]
    ]
    assert _cursor(world).listed_to == started
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert {a for _, a, _, _ in store.listings()} == {(started - settle).date().isoformat()}


def _new_meetings(world: _World, store: RecordingStore) -> None:  # noqa: F811
    """A completed first full listing, then a new meeting of each user, in walk order."""
    world.sources = [_scoped()]
    asyncio.run(source_sync.run_sync())
    for n, user in enumerate(ORDER):
        store.add_meeting(user, store.meeting(f"m-new-{n}", _days_ago(0.1)))
    store.requests.clear()


def test_an_incremental_turn_reads_the_stored_copies_at_what_it_listed_once_a_batch(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _new_meetings(world, store)
    reads: list[Any] = []
    real = source_sync.stored_copies_with_room

    async def counted(*args: Any, **kwargs: Any) -> Any:
        reads.append(kwargs.get("listed"))
        return await real(*args, **kwargs)

    monkeypatch.setattr(source_sync, "stored_copies_with_room", counted)
    monkeypatch.setattr(recording_discovery, "INCREMENTAL_BATCH", 2)
    asyncio.run(source_sync.run_sync())
    assert [len(listed) for listed in reads] == [2, 1]
    assert _written(world) == [f"m-new-{n}" for n in range(len(USERS))]


def test_an_incremental_turn_cut_while_it_lists_writes_the_batches_listed_before(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bound falls while the second batch is listed: the first batch is written, and
    the next turn starts after its last user, so a listing longer than a pass still moves."""
    _new_meetings(world, store)
    monkeypatch.setattr(recording_discovery, "INCREMENTAL_BATCH", 2)
    uncut = source_sync.Pass.cut_by
    _cut_after(monkeypatch, 3, store)  # the first batch, then the user of the second
    asyncio.run(source_sync.run_sync())
    assert _written(world) == ["m-new-0", "m-new-1"]
    assert _cursor(world).user_key == KEYS[1]
    monkeypatch.setattr(source_sync.Pass, "cut_by", uncut)
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert [user for user, *_ in store.listings()] == ORDER[2:]
    assert _written(world) == [f"m-new-{n}" for n in range(len(USERS))]


@pytest.mark.parametrize("arrives", ["meeting_transcript", "transcript_file"])
def test_an_incremental_walk_reads_a_machine_copy_again_only_once_its_listing_changes(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
    arrives: str,
) -> None:
    """A transcriber's copy of a meeting listed with no transcript file is unchanged to an
    incremental walk, which reads no meeting transcript of it and charges none of the pass
    bound. A transcript file listed since is read at once; a meeting transcript the store
    made since, at the next full walk."""
    jobs = _transcribing(monkeypatch)
    fetched = _counted_fetches(monkeypatch)
    store.scopes = f"{store.scopes} {MEETING_TRANSCRIPT_SCOPE}"
    world.sources = [_scoped(transcribe=True)]
    started = _days_ago(0.1)
    store.add_meeting(ORDER[0], store.meeting("m-1", started, transcript=False))
    store.meeting_transcripts["m-1"] = store.ready("m-1", _days_ago(0.05))
    asyncio.run(source_sync.run_sync())
    uri = "https://api.zoom.us/v2/meetings/m-1/recordings"
    # The copy a transcription job wrote, which no store transcript has replaced.
    world.docs[uri]["metadata"]["source_revision"] = media.machine_revision(started)
    store.meeting_transcripts["m-1"] = {"can_download": False}

    def walk(*, full: bool = False) -> None:
        store.requests.clear()
        fetched.clear()
        world.upserts.clear()
        asyncio.run(source_sync.run_sync(full=full))
        assert _detail(world, NAME)["status"] == "ok"

    walk()
    assert store.asked("transcript") == [] and fetched == [] and world.upserts == []
    if arrives == "transcript_file":
        store.meetings[ORDER[0]] = [store.meeting("m-1", started)]
        walk()
        assert fetched == [uri] and world.docs[uri]["metadata"]["source_revision"] == started
        return
    store.meeting_transcripts["m-1"] = store.ready("m-1", _days_ago(0.01))
    walk()
    assert store.asked("transcript") == [] and fetched == [] and world.upserts == []
    walk(full=True)
    assert store.asked("transcript") == ["m-1"] and fetched == [uri] and jobs == []
    assert world.docs[uri]["metadata"]["source_revision"] == f"{started}#meeting"


def test_a_meeting_queued_for_transcription_names_the_user_its_listing_named(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A settled meeting a user's listing names with no transcript is queued with that
    user's key, which its copy names as a transcript's copy does."""
    jobs = _transcribing(monkeypatch)
    world.sources = [_scoped(transcribe=True)]
    store.add_meeting(ORDER[1], store.meeting("m-1", _days_ago(3), transcript=False))
    asyncio.run(source_sync.run_sync())
    assert [(r.item_id, r.file_id, r.host_key) for r in jobs] == [("m-1", "v-m-1", KEYS[1])]


def test_checkpoints_are_saved_at_most_every_thirty_seconds_and_at_each_window_end(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """130 users listed one second apart in one window: a save after each 30 seconds of
    listing, four, and one at the window's end."""
    users = [f"person{n}@example.com" for n in range(130)]
    for n, email in enumerate(users):
        store.add_user(f"p-{n}", email)
    world.sources = [_scoped(users=users, backfill_days=30)]
    clock = {"t": 0.0}

    def listed(request: httpx.Request) -> httpx.Response:
        # Each listing takes a second, however often the walk reads the clock.
        if request.url.path.endswith("/recordings"):
            clock["t"] += 1.0
        return store.answer(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(listed))
    monkeypatch.setattr(recording, "get_client", lambda: client)
    saves: list[dict[str, Any]] = []
    real = recording_discovery.source_ops.save_sync_detail

    async def save(src: KnowledgeSource, changes: dict[str, Any]) -> bool:
        saves.append(changes)
        return await real(src, changes)

    monkeypatch.setattr(recording_discovery, "_monotonic", lambda: clock["t"])
    monkeypatch.setattr(recording_discovery.source_ops, "save_sync_detail", save)
    asyncio.run(source_sync.run_sync())
    assert len(saves) == len(users) // int(recording_scope.CHECKPOINT_EVERY_S) + 1
    assert not any("@" in json.dumps(s) for s in saves)


# the stall gauge


def test_the_stall_gauge_reads_the_longest_time_since_a_window_advanced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.observability import otel_probes

    now = datetime(2026, 12, 15, 12, tzinfo=UTC)
    rows = [
        ("2026-12-14T12:00:00+00:00",),  # one interval
        ("2026-12-12T12:00:00+00:00",),  # three intervals
        ("not a time",),
        ("2026-12-01T00:00:00",),  # a naive time is skipped
    ]
    series = otel_probes._recording_stall_series
    assert series(rows, now, interval_s=86400.0) == [(3.0, {})]
    assert series([("",)], now, interval_s=86400.0) == []

    class _Client:
        sql = ""

        def query(self, sql: str) -> Any:
            _Client.sql = sql
            return type("R", (), {"result_rows": rows[:1]})()

    monkeypatch.setattr(otel_probes, "_probe_client", _Client)
    monkeypatch.setattr(otel_probes.settings, "knowledge_source_sync_enabled", True)
    monkeypatch.setattr(otel_probes.settings, "knowledge_source_sync_full_interval_seconds", 43200)
    assert otel_probes._probe_recording_stall(now) == {"recording_window_stall": [(2.0, {})]}
    # An id list's config names no scope, so its rows are not read.
    assert "source_kind = 'recording'" in _Client.sql and "NOT IN ('', 'ids')" in _Client.sql
    monkeypatch.setattr(otel_probes.settings, "knowledge_source_sync_enabled", False)
    _Client.sql = ""
    assert otel_probes._probe_recording_stall(now) == {"recording_window_stall": []}
    assert _Client.sql == ""


# the probe


def test_the_probe_counts_the_people_read_and_lists_the_newest_month_of_the_first(
    world: _World,  # noqa: F811
    store: RecordingStore,
    draw_scope: Any,
) -> None:
    from server.knowledge.app import source_probes

    store.add_meeting(USERS[0], store.meeting("m-new", _days_ago(2), topic="Weekly sync"))
    store.add_meeting(USERS[0], store.meeting("m-old", _days_ago(45)))
    store.add_meeting(USERS[1], store.meeting("m-other", _days_ago(3)))
    config = recording_scope.stored(_scope_of(exclude_users=[USERS[2]]))
    found = asyncio.run(source_probes.probe("recording", config, ZOOM_KEY, items=[]))
    assert (found.users, found.documents, found.more) == (2, 1, False)
    assert [user for user, *_ in store.listings()] == [USERS[0]]


def test_the_probe_looks_up_twenty_people_eight_at_once_and_names_an_unknown_one_by_index(
    world: _World,  # noqa: F811
    store: RecordingStore,
    draw_scope: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import source_probes

    people = [f"person{n}@example.com" for n in range(25)]
    for n, email in enumerate(people):
        if n != 4:
            store.add_user(f"p-{n}", email)
    flight = {"now": 0, "most": 0}

    async def answer(request: httpx.Request) -> httpx.Response:
        flight["now"] += 1
        flight["most"] = max(flight["most"], flight["now"])
        try:
            await asyncio.sleep(0.001)
            return store.answer(request)
        finally:
            flight["now"] -= 1

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(recording, "get_client", lambda: client)
    config = _scoped(users=people).config
    found = asyncio.run(source_probes.probe("recording", config, ZOOM_KEY, items=[]))
    refused = source_probes.unknown_user_refusal(found)
    assert refused is not None
    detail = refused.to_detail()
    assert (detail["reason"], detail["index"]) == ("unknown_user", 4)
    assert "person4" not in detail["message"]
    lookups = [r for r in store.requests if r.url.path.count("/") == 3 and "/users/" in r.url.path]
    assert len(lookups) == source_probes.PROBE_USERS
    assert 1 < flight["most"] <= 8


def test_the_probe_names_an_unknown_user_by_their_index_as_sent_and_skips_excluded_ones(
    world: _World,  # noqa: F811
    store: RecordingStore,
    draw_scope: Any,
) -> None:
    """A user named twice before the unknown one, and an excluded one, move the index of
    no user: it is the position in the list the request sent. An excluded user is never
    looked up."""
    from server.knowledge.app import source_probes

    sent = [USERS[0], USERS[0].upper(), "left@example.com", USERS[1], "stranger@example.com"]
    config = _scoped(users=sent, exclude_users=["left@example.com"]).config
    found = asyncio.run(source_probes.probe("recording", config, ZOOM_KEY, items=[]))
    assert found.unknown_user == 4
    looked = [r.url.path for r in store.requests if r.url.path.count("/") == 3]
    assert len(looked) == 3 and not any("left" in path for path in looked)


def _scope_of(**config: Any) -> recording_scope.RecordingScope:
    return recording_scope.parse(_scoped(**config).config)[0]


def test_a_meeting_stopped_and_started_found_by_user_is_one_document_naming_its_files(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    """Both transcript files of an instance a user's listing names are read into one
    document, the second file's turn placed in its own file."""
    from server.knowledge.app import discussion_hits
    from server.knowledge.domain.discussion import CitedSpan

    world.sources = [_scoped()]
    meeting = store.meeting("m-1", "2026-11-03T14:00:00Z")
    first = meeting["recording_files"][0]
    second = {**first, "id": "t-m-1-b", "download_url": "https://files.zoom.us/rec/download/m-1b"}
    second["recording_start"] = "2026-11-03T14:20:00Z"
    meeting["recording_files"].append(second)
    meeting["start_time"] = _days_ago(3)
    store.add_meeting(ORDER[0], meeting)
    store.texts = {
        "m-1": "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nAda North: We keep the hash join.\n",
        "m-1b": "WEBVTT\n\n00:00:05.000 --> 00:00:08.000\nGrace West: Back after the stop.\n",
    }
    asyncio.run(source_sync.run_sync())
    uri = "https://api.zoom.us/v2/meetings/m-1/recordings"
    doc, tm = world.docs[uri], world.turn_maps[uri]
    assert doc["content"].index("We keep the hash join.") < doc["content"].index("Back after")
    assert tm.recording_files == 2
    assert [(t.recording_file, t.offset_start_ms) for t in tm.turns] == [(1, 1000), (2, 5000)]
    span = CitedSpan(
        namespace=NS,
        source_uri=uri,
        revision=1,
        doc_start=doc["content"].index("Grace West"),
        doc_end=len(doc["content"]),
        narrow=None,
        base=0,
        limit=None,
        kind="meeting",
        title="",
        source_link=None,
        item_time=None,
        link_source=None,
    )
    hit = discussion_hits.hit_discussion(tm, span, all_turns=False, link_on=True)
    assert hit.offset_text == "0:05 into recording 2 of 2"


# participants, title and speakers of a meeting found by user

PARTICIPANTS_SCOPE = "meeting:read:list_past_participants:admin"
SPEAKERS = """WEBVTT

00:00:01.000 --> 00:00:04.000
Ada North: The rollout waits for the index rebuild.

00:00:05.000 --> 00:00:09.000
Grace West: Then the migration goes first.

00:00:10.000 --> 00:00:12.000
Ada Nort: And the planner pass moves later.
"""


def test_a_meeting_found_by_user_is_titled_by_its_topic_and_ties_a_speaker_by_exact_name(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    """With the participant scope, a meeting a user's listing names is titled by its topic
    and start, its map lists its participants with their emails, and a speaker is tied to
    the one participant whose name matches exactly: never to two of that name, nor to a
    near match."""
    store.scopes = f"{store.scopes} {PARTICIPANTS_SCOPE}"
    world.sources = [_scoped()]
    start = _days_ago(3)
    store.add_meeting(ORDER[0], store.meeting("m-1", start, topic="Index review"))
    store.participants = [
        {"id": "u1", "name": "Ada North", "user_email": "ada@example.com"},
        {"id": "u2", "name": "Grace West", "user_email": "grace.w@example.com"},
        {"id": "u3", "name": "Grace West", "user_email": "grace.e@example.com"},
    ]
    store.vtt = SPEAKERS
    asyncio.run(source_sync.run_sync())
    ((inp, _),) = world.upserts
    assert inp.title == f"Index review · {start[:10]} {start[11:16]} UTC"
    tm = world.turn_maps[inp.source_uri]
    assert [(p.name, p.email) for p in tm.participants] == [
        ("Ada North", "ada@example.com"),
        ("Grace West", "grace.w@example.com"),
        ("Grace West", "grace.e@example.com"),
    ]
    assert [(t.speaker, t.speaker_ref) for t in tm.turns] == [
        ("Ada North", 0),
        ("Grace West", -1),
        ("Ada Nort", -1),
    ]


def test_a_meeting_found_by_user_without_the_participant_scope_is_written_with_none_known(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the participant scope the turn asks for no participants, writes the meeting
    with none known, and inspect answers participants `unavailable`, naming the scope."""
    from server.knowledge.app import sources as source_ops
    from server.knowledge.domain.discussion import ItemMeta

    world.sources = [_scoped()]
    store.add_meeting(ORDER[0], store.meeting("m-1", _days_ago(3)))
    store.participants = [{"id": "u1", "name": "Ada North", "user_email": "ada@example.com"}]
    metas: list[ItemMeta] = []
    write = source_sync.write_document

    async def recorded(*args: Any, item_meta: ItemMeta | None = None, **kw: Any) -> bool:
        assert item_meta is not None
        metas.append(item_meta)
        return await write(*args, item_meta=item_meta, **kw)

    monkeypatch.setattr(source_sync, "write_document", recorded)
    asyncio.run(source_sync.run_sync())
    assert _written(world) == ["m-1"]
    assert [m.participants_known for m in metas] == [False]
    assert not any(r.url.path.endswith("/participants") for r in store.requests)
    assert world.turn_maps["https://api.zoom.us/v2/meetings/m-1/recordings"].participants == ()
    answer = source_ops._participants(_detail(world, NAME))
    assert (answer["participants"], answer["missing_scope"]) == (
        "unavailable",
        recording.PARTICIPANTS_SCOPE_NAMED,
    )


def test_a_meeting_stopped_and_started_found_in_an_account_is_one_document(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    """Both transcript files of an instance an account user's listing names are read into
    one document, in their order."""
    world.sources = [_account(backfill_days=30)]
    started = datetime.now(UTC) - timedelta(days=3)
    meeting = store.meeting("m-1", started.strftime("%Y-%m-%dT%H:%M:%SZ"))
    first = meeting["recording_files"][0]
    second = {**first, "id": "t-m-1-b", "download_url": "https://files.zoom.us/rec/download/m-1b"}
    second["recording_start"] = (started + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    meeting["recording_files"].append(second)
    store.add_meeting("u-0", meeting)
    store.texts = {
        "m-1": "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nAda North: We keep the hash join.\n",
        "m-1b": "WEBVTT\n\n00:00:05.000 --> 00:00:08.000\nGrace West: Back after the stop.\n",
    }
    asyncio.run(source_sync.run_sync())
    uri = "https://api.zoom.us/v2/meetings/m-1/recordings"
    assert list(world.docs) == [uri]
    doc, tm = world.docs[uri], world.turn_maps[uri]
    assert tm.recording_files == 2
    assert doc["content"].index("We keep the hash join.") < doc["content"].index("Back after")
