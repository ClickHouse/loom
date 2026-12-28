"""A recording source's scope, parsed and kept: its refusals in order, the config a row
keeps (an id list exactly as a build before the scope reads it), the fleet gate, what
widens the notice, the month windows of a listing, the cursor a state holds and what a
reader sees of it, the full requests a walk has taken, and the audit's and the notice's
view of the people named."""

from __future__ import annotations

import dataclasses
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from server.core.errors import BadConfigError
from server.knowledge.domain import media
from server.knowledge.domain import recording_scope as rs
from server.knowledge.domain import sources as domain

USERS = ["ada@example.com", "u-grace"]


def _scope(**config: Any) -> rs.RecordingScope:
    return rs.parse({"provider": "zoom", "scope": "users", "users": USERS} | config)[0]


@pytest.mark.parametrize(
    ("config", "message"),
    [
        (
            {"provider": "zoom", "ids": ["123456789"], "host": "h", "x": 1},
            "unknown config key 'host' and 1 more",
        ),
        ({"provider": "meet", "ids": ["123456789"]}, "config.provider: one of zoom"),
        ({"provider": "zoom", "scope": "everyone"}, "config.scope: one of ids, users, account"),
        ({"provider": "zoom", "scope": "account"}, "config.audience: an account scope names"),
        (
            {"provider": "zoom", "scope": "account", "audience": "everyone"},
            "config.audience: one of namespace, participants",
        ),
        (
            {
                "provider": "zoom",
                "scope": "account",
                "audience": "namespace",
                "audience_groups": [],
            },
            "config.audience_groups: only a participants audience",
        ),
        (
            {
                "provider": "zoom",
                "scope": "account",
                "audience": "participants",
                "audience_groups": [f"team{n}@example.com" for n in range(21)],
            },
            "a list of at most 20 group emails",
        ),
        (
            {
                "provider": "zoom",
                "scope": "account",
                "audience": "participants",
                "audience_groups": ["team@example.com", "not a group"],
            },
            "config.audience_groups[1]: not a group email",
        ),
        (
            {"provider": "zoom", "scope": "users", "users": USERS, "ids": ["123456789"]},
            "config.ids: only an ids scope",
        ),
        (
            {"provider": "zoom", "ids": ["123456789"], "users": USERS},
            "config.users: only a users scope",
        ),
        (
            {"provider": "zoom", "ids": ["123456789"], "exclude_users": []},
            "config.exclude_users: only a users",
        ),
        (
            {"provider": "zoom", "ids": ["123456789"], "backfill_days": 30},
            "an ids scope lists its last 30 days",
        ),
        ({"provider": "zoom", "scope": "users", "users": USERS, "backfill_days": 0}, "1 to 3650"),
        (
            {"provider": "zoom", "scope": "users", "users": USERS, "backfill_days": True},
            "1 to 3650",
        ),
        (
            {"provider": "zoom", "scope": "users", "users": USERS, "participants_notified": "yes"},
            "true or false",
        ),
        (
            {"provider": "zoom", "scope": "users", "users": ["ada@example.com", "a b@x"]},
            "config.users[1]: not a",
        ),
        (
            {"provider": "zoom", "ids": ["123456789"], "transcripts": "meeting"},
            "config.transcripts: one of all, cloud",
        ),
        (
            {"provider": "zoom", "ids": ["123456789"], "summaries": "yes"},
            "config.summaries: true or false",
        ),
        (
            {"provider": "zoom", "ids": ["123456789"], "transcribe": 1},
            "config.transcribe: true or false",
        ),
        (
            {"provider": "zoom", "scope": "users", "users": USERS, "exclude_users": USERS},
            "config.exclude_users: it leaves out every user in config.users",
        ),
        ({"provider": "zoom", "scope": "users", "users": []}, "a list of 1 to 500"),
        (
            {"provider": "zoom", "scope": "users", "users": [f"u{n}" for n in range(501)]},
            "a list of 1 to 500",
        ),
    ],
)
def test_a_config_is_refused_by_its_first_wrong_field(config: dict[str, Any], message: str) -> None:
    with pytest.raises(BadConfigError, match=message.replace("[", r"\[").replace("]", r"\]")):
        rs.parse(config)


def test_an_account_without_an_audience_is_refused_by_its_reason() -> None:
    with pytest.raises(BadConfigError) as refused:
        rs.parse({"provider": "zoom", "scope": "account", "exclude_users": ["u-grace"]})
    assert refused.value.to_detail()["reason"] == "audience_required"


def test_an_account_keeps_its_audience_and_its_groups_once_lower_cased() -> None:
    scope, _ = rs.parse(
        {
            "provider": "zoom",
            "scope": "account",
            "audience": "participants",
            "audience_groups": ["Team@Example.com", "team@example.com", "leads@example.com"],
            "exclude_users": ["u-grace"],
        }
    )
    assert (scope.scope, scope.audience) == ("account", "participants")
    assert rs.stored(scope) == {
        "provider": "zoom",
        "scope": "account",
        "exclude_users": ["u-grace"],
        "audience": "participants",
        "audience_groups": ["leads@example.com", "team@example.com"],
    }
    whole = rs.parse({"provider": "zoom", "scope": "account", "audience": "namespace"})[0]
    assert rs.stored(whole) == {"provider": "zoom", "scope": "account", "audience": "namespace"}
    # A users scope read by the namespace keeps no audience, as it did before one existed.
    assert "audience" not in rs.stored(_scope(audience="namespace"))
    assert rs.stored(_scope(audience="participants"))["audience"] == "participants"
    # An ids scope read by attendees is no longer the id list an older build reads.
    ids = rs.parse({"provider": "zoom", "ids": ["123456789"], "audience": "participants"})[0]
    assert not rs.is_id_list(rs.stored(ids))


def test_a_refusal_never_echoes_a_person() -> None:
    with pytest.raises(BadConfigError) as refused:
        rs.parse({"provider": "zoom", "scope": "users", "users": ["not an@email@example.com"]})
    assert "example.com" not in str(refused.value)


def test_an_ids_scope_is_kept_as_the_exact_id_list_an_older_build_reads() -> None:
    explicit = rs.parse({"provider": "zoom", "scope": "ids", "ids": [85746065432, "85746065432"]})
    assert rs.stored(explicit[0]) == {"provider": "zoom", "ids": ["85746065432"]}
    assert rs.is_id_list(rs.stored(explicit[0]))
    assert domain.parse_config(
        "recording", {"provider": "zoom", "scope": "ids", "ids": ["123456789"]}
    ) == {
        "provider": "zoom",
        "ids": ["123456789"],
    }


def test_a_users_scope_keeps_its_people_once_and_drops_defaults_and_the_statement() -> None:
    scope, notified = rs.parse(
        {
            "provider": "zoom",
            "scope": "users",
            "users": ["Ada@Example.com", "ada@example.com", "u-grace"],
            "exclude_users": [],
            "backfill_days": 30,
            "participants_notified": True,
        }
    )
    assert notified is True
    assert rs.stored(scope) == {
        "provider": "zoom",
        "scope": "users",
        "users": ["ada@example.com", "u-grace"],
    }
    wide = _scope(exclude_users=["u-grace"], backfill_days=90)
    assert rs.stored(wide) == {
        "provider": "zoom",
        "scope": "users",
        "users": USERS,
        "exclude_users": ["u-grace"],
        "backfill_days": 90,
    }
    assert not rs.is_id_list(rs.stored(wide))
    assert rs.stored_or_none({"provider": "zoom", "scope": "later"}) is None
    # The same people in another order are the same config, with the same digest.
    turned = _scope(users=USERS[::-1])
    assert rs.stored(turned) == rs.stored(_scope()) and turned.users == tuple(USERS[::-1])
    assert rs.config_sha256(turned) == rs.config_sha256(_scope())


def test_the_users_read_are_named_by_their_first_index_as_sent() -> None:
    config = {
        "provider": "zoom",
        "scope": "users",
        "users": ["u-grace", "Ada@Example.com", "u-grace", "left@example.com", "ada@example.com"],
        "exclude_users": ["Left@example.com"],
    }
    assert rs.first_named(config, rs.parse(config)[0]) == [(0, "u-grace"), (1, "ada@example.com")]


def test_the_gate_is_the_highest_marker_of_the_keys_sent() -> None:
    assert rs.gate_of({"provider": "zoom", "ids": ["123456789"]}) == 0
    assert rs.gate_of({"provider": "zoom", "scope": "ids", "ids": ["123456789"]}) == 0
    assert (
        rs.gate_of({"provider": "zoom", "scope": "users", "users": USERS})
        == rs.RECORDING_SCOPE_MIGRATION
    )
    assert rs.gate_of({"provider": "zoom", "ids": ["1"], "participants_notified": False}) == 0
    # The content options wait for their own marker, and only at a value other than the
    # default.
    plain = {"provider": "zoom", "ids": ["123456789"]}
    assert rs.gate_of(plain | {"transcripts": "all", "summaries": False}) == 0
    assert rs.gate_of(plain | {"transcripts": "cloud"}) == rs.RECORDING_CONTENT_MIGRATION
    assert rs.gate_of(plain | {"summaries": True}) == rs.RECORDING_CONTENT_MIGRATION
    users = {"provider": "zoom", "scope": "users", "users": USERS, "summaries": True}
    assert rs.gate_of(users) == max(rs.RECORDING_CONTENT_MIGRATION, rs.RECORDING_SCOPE_MIGRATION)
    # An account scope and a participants audience wait for the audience marker.
    account = {"provider": "zoom", "scope": "account", "audience": "namespace"}
    assert rs.gate_of(account) == rs.RECORDING_AUDIENCE_MIGRATION
    assert rs.RECORDING_AUDIENCE_MIGRATION > rs.RECORDING_SCOPE_MIGRATION
    users = {"provider": "zoom", "scope": "users", "users": USERS}
    assert rs.gate_of(users | {"audience": "namespace"}) == rs.RECORDING_SCOPE_MIGRATION
    assert rs.gate_of(users | {"audience": "participants"}) == rs.RECORDING_AUDIENCE_MIGRATION
    groups = {"audience": "participants", "audience_groups": ["team@example.com"]}
    assert rs.gate_of(users | groups) == rs.RECORDING_AUDIENCE_MIGRATION
    # Transcription waits for the marker of the build that transcribes a source's media.
    assert rs.gate_of(plain | {"transcribe": False}) == 0
    assert rs.gate_of(plain | {"transcribe": True}) == media.SOURCE_MEDIA_MIGRATION
    assert media.SOURCE_MEDIA_MIGRATION > rs.RECORDING_AUDIENCE_MIGRATION


def test_the_content_options_are_kept_off_their_defaults_on_every_scope() -> None:
    ids = rs.parse({"provider": "zoom", "ids": ["123456789"], "transcripts": "all"})[0]
    assert rs.stored(ids) == {"provider": "zoom", "ids": ["123456789"]}
    both = rs.parse(
        {"provider": "zoom", "ids": ["123456789"], "transcripts": "cloud", "summaries": True}
    )[0]
    assert (both.transcripts, both.summaries) == ("cloud", True)
    kept = rs.stored(both)
    assert kept == {
        "provider": "zoom",
        "ids": ["123456789"],
        "transcripts": "cloud",
        "summaries": True,
    }
    # A build before the scope must not read it as an id list.
    assert not rs.is_id_list(kept)
    assert rs.stored_or_none(kept) == both
    assert rs.stored(_scope(summaries=True)) == {
        "provider": "zoom",
        "scope": "users",
        "users": USERS,
        "summaries": True,
    }
    transcribed = rs.parse({"provider": "zoom", "ids": ["123456789"], "transcribe": True})[0]
    assert transcribed.transcribe
    assert rs.stored(transcribed) == {"provider": "zoom", "ids": ["123456789"], "transcribe": True}
    assert rs.stored_or_none(rs.stored(transcribed)) == transcribed
    assert "transcribe" not in rs.stored(_scope(transcribe=False))


def test_what_widens_the_notice() -> None:
    narrow = _scope()
    assert rs.widens(None, narrow)
    assert rs.widens(rs.parse({"provider": "zoom", "ids": ["123456789"]})[0], narrow)
    assert rs.widens(narrow, _scope(users=[*USERS, "alan@example.com"]))
    assert rs.widens(_scope(exclude_users=["u-grace"]), narrow)
    assert rs.widens(narrow, _scope(backfill_days=60))
    assert not rs.widens(narrow, _scope(users=USERS[:1]))
    assert not rs.widens(narrow, _scope(exclude_users=["u-grace"]))
    assert not rs.widens(_scope(backfill_days=60), narrow)
    # Copying the summaries copies more of each meeting than the notice said.
    assert rs.widens(narrow, _scope(summaries=True))
    assert not rs.widens(_scope(summaries=True), narrow)
    assert not rs.widens(narrow, _scope(transcripts="cloud"))
    # Transcribing a meeting's audio copies meetings the notice said were not copied.
    assert rs.widens(narrow, _scope(transcribe=True))
    assert not rs.widens(_scope(transcribe=True), narrow)
    # An account reads everyone but the excluded users.
    account = rs.parse(
        {"provider": "zoom", "scope": "account", "audience": "namespace", "exclude_users": USERS}
    )[0]
    assert rs.widens(narrow, account)
    assert rs.widens(account, _scope())
    assert not rs.widens(account, _scope(users=["alan@example.com"]))
    assert rs.widens(account, dataclasses.replace(account, exclude_users=frozenset(USERS[:1])))
    # One group more shows each copy to more readers.
    attendees = _scope(audience="participants", audience_groups=["team@example.com"])
    assert rs.widens(
        attendees,
        _scope(audience="participants", audience_groups=["team@example.com", "all@example.com"]),
    )
    assert not rs.widens(attendees, _scope(audience="participants"))


def test_the_windows_of_a_listing_cover_its_days_newest_first_a_month_at_most() -> None:
    started = datetime(2026, 12, 15, 9, tzinfo=UTC)
    windows = rs.plan_windows(started, 90)
    assert windows[0] == (date(2026, 11, 16), date(2026, 12, 15))
    assert windows[-1][0] == date(2026, 12, 15) - timedelta(days=89)
    assert sum(map(rs.window_days, windows)) == 90 and len(windows) == 3
    assert all(rs.window_days(w) <= rs.WINDOW_DAYS for w in windows)
    assert all(a[0] == b[1] + timedelta(days=1) for a, b in zip(windows, windows[1:], strict=False))
    assert rs.plan_windows(started, 1) == [(date(2026, 12, 15), date(2026, 12, 15))]
    assert len(rs.plan_windows(started, 3650)) == 122


def test_an_incremental_window_reaches_two_days_back_and_none_past_a_month() -> None:
    now = datetime(2026, 12, 15, 9, tzinfo=UTC)
    assert rs.incremental_window(now - timedelta(hours=1), now) == (
        date(2026, 12, 13),
        date(2026, 12, 15),
    )
    assert rs.incremental_window(now - timedelta(days=40), now) is None
    assert not rs.settled(now - timedelta(hours=47), now)
    assert rs.settled(now - timedelta(hours=48), now)


def test_a_cursor_holds_no_person_and_reads_back_or_not_at_all() -> None:
    started = datetime(2026, 12, 15, 9, tzinfo=UTC)
    cursor = rs.WindowCursor("full", started, 1, rs.user_key("s", "ada@example.com"), None)
    assert rs.decoded(cursor.encoded()) == cursor
    assert "ada" not in str(cursor.encoded()) and len(cursor.user_key) == 16
    for bad in (
        None,
        [],
        {"phase": "other"},
        cursor.encoded() | {"window": -1},
        cursor.encoded() | {"window": True},
    ):
        assert rs.decoded(bad) is None
    naive = cursor.encoded() | {"started_at": "2026-12-15T09:00:00"}
    assert rs.decoded(naive) is None


def test_a_reader_sees_the_phase_and_the_window_end() -> None:
    started = datetime(2026, 12, 15, 9, tzinfo=UTC)
    backfill = rs.WindowCursor("full", started, 1, "", None).encoded()
    assert rs.window_shown(backfill) == {"window_phase": "backfill", "window_end": "2026-11-15"}
    full = rs.WindowCursor("full", started, 0, "", started - timedelta(days=1)).encoded()
    assert rs.window_shown(full)["window_phase"] == "full"
    incremental = rs.WindowCursor(
        "incremental", started, 0, "", started - timedelta(days=1)
    ).encoded()
    assert rs.window_shown(incremental) == {
        "window_phase": "incremental",
        "window_end": "2026-12-15",
    }
    assert rs.window_shown(None) == {}
    shown = domain.sync_of_state(
        {"window_cursor": backfill, "days_listed": 30, "page_token_expired": 1}
    )
    assert (shown["window_phase"], shown["days_listed"], shown["page_token_expired"]) == (
        "backfill",
        30,
        1,
    )
    assert "window_cursor" not in shown


def test_a_full_request_waits_until_a_walk_that_began_after_it_takes_it() -> None:
    began = datetime(2026, 12, 15, 9, tzinfo=UTC)
    before, after = (began + timedelta(seconds=s) for s in (-1, 1))
    running = rs.WindowCursor("full", began, 1, "", None)
    ended = rs.WindowCursor("incremental", after, 0, "", began)
    for cursor, walked in ((running, {}), (ended, {"full_walked_from": began.isoformat()})):
        asked = walked | {"full": True, "requested_at": after.isoformat()}
        assert domain.full_request_waits(asked, cursor)
        assert not domain.full_request_waits(asked | {"requested_at": before.isoformat()}, cursor)
        assert not domain.full_request_waits(asked | {"full": False}, cursor)
    # A state no walk wrote, as every source of another kind keeps.
    assert domain.full_request_waits({"full": True, "requested_at": before.isoformat()}, None)
    assert not domain.full_request_waits({"full": True}, None)


def test_a_walk_reads_each_kept_user_once_by_key() -> None:
    order = rs.walk_order(
        "s", ["ada@example.com", "u-grace", "alan@example.com"], frozenset({"u-grace"})
    )
    assert [u for _, u in order] == sorted(
        ["ada@example.com", "alan@example.com"], key=lambda u: rs.user_key("s", u)
    )
    assert rs.user_key("s", "ada@example.com") != rs.user_key("t", "ada@example.com")


def test_the_audit_and_the_notice_name_no_person() -> None:
    config = rs.stored(_scope(exclude_users=["u-grace"]))
    audited = rs.audit_config(config)
    assert audited["users"]["count"] == 2 and len(audited["users"]["sha256"]) == 64
    assert audited["exclude_users"]["count"] == 1
    assert "ada" not in str(audited) and "grace" not in str(audited)
    # A group is any email, so a person's address may stand for one.
    attendees = rs.stored(_scope(audience="participants", audience_groups=["ada@example.com"]))
    audited = rs.audit_config(attendees)
    assert audited["audience_groups"]["count"] == 1 and "ada" not in str(audited)
    assert rs.audit_config({"provider": "zoom", "ids": ["123456789"]}) == {
        "provider": "zoom",
        "ids": ["123456789"],
    }
    notice = rs.notice_text(_scope(backfill_days=90), namespace_title="Engineering")
    assert '"Engineering"' in notice and "last 90 days" in notice and "2 people" in notice
    assert "ada" not in notice and "grace" not in notice
    # It counts the people read: an excluded user is not one of them.
    notice = rs.notice_text(_scope(exclude_users=["u-grace"]), namespace_title="Engineering")
    assert "by the 1 person this source names" in notice
    assert "summary" not in notice
    summaries = rs.notice_text(_scope(summaries=True), namespace_title="Engineering")
    assert "The meeting store's AI-written summary of each meeting is copied too." in summaries
    assert rs.TRANSCRIBE_NOTICE not in notice
    transcribed = rs.notice_text(_scope(transcribe=True), namespace_title="Engineering")
    assert rs.TRANSCRIBE_NOTICE in transcribed
    assert "Every reader of the namespace can read the copies." in notice


def test_the_notice_of_an_attendees_audience_says_who_reads_each_copy() -> None:
    namespace = "Every reader of the namespace can read the copies."
    attendees = rs.notice_text(_scope(audience="participants"), namespace_title="Engineering")
    assert "Only each meeting's attendees can read its copy." in attendees
    assert namespace not in attendees
    grouped = rs.notice_text(
        _scope(audience="participants", audience_groups=["team@example.com"]),
        namespace_title="Engineering",
    )
    assert (
        "Only each meeting's attendees can read its copy, and the members of the groups this "
        "source names once Loom holds their membership." in grouped
    )
    assert "team@example.com" not in grouped and namespace not in grouped
    account = rs.parse({"provider": "zoom", "scope": "account", "audience": "namespace"})[0]
    whole = rs.notice_text(account, namespace_title="Engineering")
    assert "by everyone in the account" in whole and namespace in whole


def test_the_config_digest_follows_the_kept_config_alone() -> None:
    assert rs.config_sha256(_scope()) == rs.config_sha256(_scope(participants_notified=True))
    assert rs.config_sha256(_scope()) == rs.config_sha256(_scope(backfill_days=30))
    assert rs.config_sha256(_scope()) != rs.config_sha256(_scope(backfill_days=31))
