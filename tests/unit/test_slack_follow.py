"""A Slack follow item's resolution (`server.knowledge.domain.slack_follow`): which joined
channels it follows, when each waits for its notice, reads, stops and comes back, the
follow limit, an older source's channels and a failed listing. Pure: no I/O."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.core.errors import BadConfigError
from server.knowledge.domain import slack_follow as sf
from server.knowledge.domain.slack import channel_entry, stored_entry
from server.knowledge.domain.sources import parse_items, require_propose_patterns

NOW = "2026-12-01T10:00:00+00:00"
LATER = "2026-12-02T10:00:00+00:00"
NOTICE = "a" * 64


def _c(cid: str, name: str, **flags: bool) -> sf.Candidate:
    return sf.Candidate(
        cid,
        name,
        flags.get("private", False),
        flags.get("shared", False),
        flags.get("archived", False),
    )


def _resolve(
    candidates: list[sf.Candidate] | None,
    entries: dict[str, dict[str, Any]] | None = None,
    *,
    follow: sf.FollowItem | None = None,
    explicit: frozenset[str] = frozenset(),
    claimed: frozenset[str] = frozenset(),
    cap: int = 500,
    notice: str = NOTICE,
    looked_up: dict[str, str] | None = None,
    confirmed: dict[str, sf.Confirmation] | None = None,
    now: str = NOW,
    private_allowed: bool = False,
) -> sf.Resolution:
    return sf.resolve(
        candidates,
        entries or {},
        follow=follow or sf.FollowItem(),
        explicit=explicit,
        claimed=claimed,
        cap=cap,
        notice_sha256=notice,
        private_allowed=private_allowed,
        looked_up=looked_up or {},
        confirmed=confirmed or {},
        now=now,
    )


def _reading(name: str, at: str = NOW, **keys: str) -> dict[str, Any]:
    return channel_entry(
        read_from=at,
        name=name,
        follow="reading",
        followed_since=at,
        confirmed_at=at,
        notice_sha256=NOTICE,
        **keys,
    )


def _pending(name: str, since: str = NOW) -> dict[str, Any]:
    return channel_entry(
        name=name, follow="pending_notice", followed_since=since, pending_since=since
    )


def test_public_unshared_channels_wait_for_their_notice_and_read_once_confirmed() -> None:
    joined = [
        _c("C0000000A", "eng-api"),
        _c("C0000000B", "ops"),
        _c("C0000000C", "partners", shared=True),
    ]
    first = _resolve(joined)
    assert first.read and set(first.pending) == {"C0000000A", "C0000000B"}
    assert first.reading == ()
    assert "C0000000C" not in first.entries
    assert first.entries["C0000000A"]["pending_since"] == NOW

    confirmed = {cid: sf.Confirmation(LATER, NOTICE) for cid in ("C0000000A", "C0000000B")}
    second = _resolve(joined, dict(first.entries), confirmed=confirmed, now=LATER)
    assert set(second.reading) == {"C0000000A", "C0000000B"}
    for cid in ("C0000000A", "C0000000B"):
        entry = second.entries[cid]
        assert entry["follow"] == "reading"
        assert entry["read_from"] == entry["confirmed_at"] == LATER
        assert entry["notice_sha256"] == NOTICE
        assert entry["followed_since"] == NOW


def test_patterns_follow_included_names_less_excluded_ones() -> None:
    follow = sf.FollowItem(include=("eng-*",), exclude=("eng-social*",))
    joined = [
        _c("C0000000A", "eng-api"),
        _c("C0000000B", "eng-social"),
        _c("C0000000C", "eng-social-x"),
        _c("C0000000D", "ops"),
    ]
    assert set(_resolve(joined, follow=follow).entries) == {"C0000000A"}


def test_matches_reads_star_question_mark_and_an_empty_include() -> None:
    assert sf.matches("anything", sf.FollowItem())
    assert sf.matches("eng-a", sf.FollowItem(include=("eng-?",)))
    assert not sf.matches("eng-ab", sf.FollowItem(include=("eng-?",)))
    assert sf.matches("eng-ab", sf.FollowItem(include=("eng-*",)))
    assert not sf.matches("ops", sf.FollowItem(include=("eng-*",)))
    assert not sf.matches("eng-x", sf.FollowItem(exclude=("eng-*",)))


@pytest.mark.parametrize(
    "item",
    [
        {"type": "follow", "include": ["eng-[ab]"]},
        {"type": "follow", "include": ["x" * 101]},
        {"type": "follow", "exclude": [f"p{n}" for n in range(21)]},
        {"type": "follow", "include": "eng-*"},
    ],
)
def test_a_pattern_outside_the_bounds_is_refused(item: dict[str, Any]) -> None:
    with pytest.raises(BadConfigError) as e:
        parse_items("slack", [item])
    assert "at most 20 patterns of 1 to 100 characters: a-z, 0-9, -, _, * and ?" in e.value.message


def test_patterns_are_lower_cased_each_once_and_a_second_follow_item_is_refused() -> None:
    parsed = parse_items("slack", [{"type": "follow", "include": ["Eng-*", "eng-*", "ops"]}])
    assert parsed == [{"type": "follow", "include": ["eng-*", "ops"], "exclude": []}]
    with pytest.raises(BadConfigError) as e:
        parse_items("slack", [{"type": "follow"}, {"type": "follow", "include": ["ops"]}])
    assert e.value.message == "items: one follow item per source"
    assert parse_items("slack", [{"type": "follow"}, {"type": "follow"}]) == [
        {"type": "follow", "include": [], "exclude": []}
    ]


def test_a_channel_the_app_left_stops_after_two_complete_resolutions_and_comes_back() -> None:
    entries = {"C0000000A": _reading("eng-api", walked_at=NOW)}
    absent = {"C0000000A": sf.NOT_IN_CHANNEL}
    once = _resolve([], entries, looked_up=absent)
    assert once.entries["C0000000A"]["follow"] == "reading"
    assert once.entries["C0000000A"]["absent_resolutions"] == "1"
    assert once.retire == ()

    twice = _resolve([], dict(once.entries), looked_up=absent)
    assert twice.entries["C0000000A"]["follow"] == "stopped"
    assert twice.retire == ("C0000000A",)

    confirmed = {"C0000000A": sf.Confirmation(NOW, NOTICE)}
    back = _resolve(
        [_c("C0000000A", "eng-api")], dict(twice.entries), confirmed=confirmed, now=LATER
    )
    entry = back.entries["C0000000A"]
    assert back.restore == ("C0000000A",) and back.reading == ("C0000000A",)
    assert entry["follow"] == "reading" and entry["walked_at"] == "" and entry["since"] == ""
    assert entry["absent_resolutions"] == "0"


def test_a_channel_gone_private_stops_after_two_resolutions_and_comes_back_waiting() -> None:
    entries = {"C0000000A": _reading("eng-api", status="channel_private")}
    gone = {"C0000000A": sf.GONE}
    once = _resolve([], entries, looked_up=gone)
    assert once.entries["C0000000A"]["follow"] == "reading" and once.retire == ()
    twice = _resolve([], dict(once.entries), looked_up=gone)
    assert twice.entries["C0000000A"]["follow"] == "stopped"
    assert twice.retire == ("C0000000A",)

    confirmed = {"C0000000A": sf.Confirmation(NOW, NOTICE)}
    back = _resolve(
        [_c("C0000000A", "eng-api")], dict(twice.entries), confirmed=confirmed, now=LATER
    )
    assert back.entries["C0000000A"]["follow"] == "pending_notice"
    assert back.pending == ("C0000000A",) and back.reading == () and back.restore == ()


def test_a_channel_back_after_its_notice_changed_waits_again() -> None:
    entries = {"C0000000A": channel_entry(_reading("eng-api"), follow="stopped")}
    confirmed = {"C0000000A": sf.Confirmation(NOW, "b" * 64)}
    back = _resolve([_c("C0000000A", "eng-api")], entries, confirmed=confirmed, now=LATER)
    assert back.entries["C0000000A"]["follow"] == "pending_notice"
    assert back.entries["C0000000A"]["pending_since"] == LATER
    assert back.pending == ("C0000000A",) and back.restore == ()


def test_past_the_follow_limit_the_last_names_are_skipped_and_read_channels_keep_places() -> None:
    joined = [_c(f"C{n:08d}", f"chan-{n:04d}") for n in range(600)]
    res = _resolve(joined, cap=500)
    places = [e for e in res.entries.values() if e["follow"] == "pending_notice"]
    assert len(places) == 500 and res.capped_count == 100
    assert list(res.capped) == [f"chan-{n:04d}" for n in range(500, 600)]

    reading = {f"C{n:08d}": _reading(f"chan-{n:04d}") for n in range(500)}
    newcomers = [_c(f"D{n:08d}", f"aaa-{n:02d}") for n in range(50)]
    later = _resolve([*joined[:500], *newcomers], reading, cap=500)
    assert all(later.entries[f"C{n:08d}"]["follow"] == "reading" for n in range(500))
    assert later.capped == tuple(f"aaa-{n:02d}" for n in range(50))


def test_a_lower_follow_limit_leaves_out_a_waiting_channel_before_a_read_one() -> None:
    """Fails when a lower limit stops a read channel to keep a place for one that waits
    for its notice and reads nothing yet."""
    entries = {"C0000000A": _pending("aaa-ops"), "C0000000B": _reading("eng-api")}
    res = _resolve([_c(cid, e["name"]) for cid, e in entries.items()], entries, cap=1)
    assert res.entries["C0000000B"]["follow"] == "reading" and res.reading == ("C0000000B",)
    assert res.entries["C0000000A"]["follow"] == "follow_capped" and res.capped == ("aaa-ops",)


@pytest.mark.parametrize(
    ("change", "status", "stopped_at"),
    [
        ("shared", "channel_external", LATER),
        ("private", "channel_private", LATER),
        ("archived", "archived", ""),
    ],
)
def test_a_read_channel_the_follow_limit_left_out_takes_the_listing_s_status(
    change: str, status: str, stopped_at: str
) -> None:
    """Fails when a channel read before the follow limit left it out keeps its status
    after the listing shows it shared or private: no channel check reads it, so its copies
    would never reach the privacy removal."""
    capped = channel_entry(_reading("eng-api"), follow="follow_capped")
    joined = [_c("C0000000A", "eng-api", **{change: True})]
    res = _resolve(joined, {"C0000000A": capped}, now=LATER)
    entry = res.entries["C0000000A"]
    assert (entry["follow"], entry["status"], entry["stopped_at"]) == (
        "follow_capped",
        status,
        stopped_at,
    )
    assert res.reading == () and res.retire == ()
    # A status that stopped it is kept, with when it stopped, as the channel check keeps it.
    again = _resolve(joined, dict(res.entries), now="2026-12-03T10:00:00+00:00")
    assert again.entries["C0000000A"]["stopped_at"] == stopped_at
    # One left out before it was read holds no copies, so nothing of it is removed.
    unread = channel_entry(name="eng-api", follow="follow_capped", followed_since=NOW)
    assert _resolve(joined, {"C0000000A": unread}).entries["C0000000A"]["status"] == "ok"


@pytest.mark.parametrize(
    ("change", "status", "stopped_at"),
    [("shared", "channel_external", LATER), ("archived", "archived", "")],
)
def test_a_private_source_s_channel_the_follow_limit_left_out_takes_its_check_s_status(
    change: str, status: str, stopped_at: str
) -> None:
    """Fails when a private source's channel read before the follow limit left it out is
    marked `channel_private` once the listing shows it archived or shared: an archived
    channel's copies would be removed as for a change of audience, which a public
    source's archived channel keeps."""
    capped = channel_entry(_reading("secret-api"), follow="follow_capped")
    joined = [_c("G0000000A", "secret-api", private=True, **{change: True})]
    res = _resolve(joined, {"G0000000A": capped}, now=LATER, private_allowed=True)
    entry = res.entries["G0000000A"]
    assert (entry["follow"], entry["status"], entry["stopped_at"]) == (
        "follow_capped",
        status,
        stopped_at,
    )


def test_a_channel_an_older_source_holds_is_left_to_it() -> None:
    res = _resolve(
        [_c("C0000000X", "shared-x"), _c("C0000000A", "eng-api")], claimed=frozenset({"C0000000X"})
    )
    assert res.overlap == ("shared-x",)
    assert res.entries["C0000000X"]["follow"] == "overlap"
    assert "C0000000X" not in res.pending and "C0000000X" not in res.reading


def test_an_older_source_taking_a_channel_retires_only_the_copies_read() -> None:
    """Fails when a channel that waited for its notice, nothing of it read, counts as
    retired once an older source holds it."""
    entries = {"C0000000A": _reading("eng-api"), "C0000000B": _pending("eng-ops")}
    joined = [_c("C0000000A", "eng-api"), _c("C0000000B", "eng-ops")]
    res = _resolve(joined, entries, claimed=frozenset(entries))
    assert {cid: e["follow"] for cid, e in res.entries.items()} == {
        "C0000000A": "overlap",
        "C0000000B": "overlap",
    }
    assert res.retire == ("C0000000A",)


def test_a_newly_excluded_channel_stops_at_this_resolution_and_one_never_read_leaves() -> None:
    """Fails when a channel a pattern no longer matches that holds no copies (waiting, or
    left out past the follow limit before it was read) is kept as stopped: such entries
    would fill FOLLOW_STOPPED_KEPT and trim out the read channels a rejoin restores."""
    entries = {
        "C0000000A": _reading("eng-social"),
        "C0000000B": _pending("eng-social-ops"),
        "C0000000C": channel_entry(name="eng-social-x", follow="follow_capped", followed_since=NOW),
        "C0000000D": channel_entry(_reading("eng-social-y"), follow="follow_capped"),
    }
    joined = [_c(cid, e["name"]) for cid, e in entries.items()]
    res = _resolve(joined, entries, follow=sf.FollowItem(exclude=("eng-social*",)))
    assert {cid: e["follow"] for cid, e in res.entries.items()} == {
        "C0000000A": "stopped",
        "C0000000D": "stopped",
    }
    assert res.retire == ("C0000000A", "C0000000D")


def test_a_failed_listing_changes_nothing() -> None:
    entries = {"C0000000A": _reading("eng-api"), "C0000000B": _pending("ops")}
    res = _resolve(None, entries, looked_up={"C0000000A": sf.NOT_IN_CHANNEL})
    assert not res.read and res.entries is entries
    assert res.pending == () and res.retire == () and res.reading == ()


def test_an_unread_lookup_changes_nothing() -> None:
    entries = {"C0000000A": _reading("eng-api")}
    res = _resolve([], entries, looked_up={"C0000000A": sf.UNREAD})
    assert res.entries["C0000000A"]["follow"] == "reading"
    assert res.entries["C0000000A"]["absent_resolutions"] == "0"


def test_a_waiting_channel_missing_twice_is_dropped_never_retired() -> None:
    once = _resolve([], {"C0000000B": _pending("ops")})
    assert once.entries["C0000000B"]["absent_resolutions"] == "1"
    twice = _resolve([], dict(once.entries))
    assert "C0000000B" not in twice.entries and twice.retire == ()


@pytest.mark.parametrize("change", ["shared", "archived"])
def test_a_waiting_channel_shared_or_archived_leaves_and_a_read_one_is_left_to_the_check(
    change: str,
) -> None:
    """Fails when a waiting channel that can no longer be read keeps counting as waiting,
    or when a read one is stopped before the channel check reads its status."""
    entries = {"C0000000A": _reading("eng-api"), "C0000000B": _pending("ops")}
    joined = [
        _c("C0000000A", "eng-api", **{change: True}),
        _c("C0000000B", "ops", **{change: True}),
    ]
    res = _resolve(joined, entries)
    assert "C0000000B" not in res.entries and res.retire == ()
    assert res.entries["C0000000A"]["follow"] == "reading"
    assert sf.pending_summary(res.entries, {}, sf.FollowItem(), NOTICE) == (0, {})


def test_a_waiting_channel_whose_copies_owe_their_privacy_removal_stops_instead() -> None:
    """Fails when a waiting channel read before it turned private is dropped with its
    privacy removal unfinished: the dropped entry's copies would only be retired."""
    owed = channel_entry(_pending("ops"), status="channel_private")
    res = _resolve([_c("C0000000B", "ops", archived=True)], {"C0000000B": owed})
    assert res.entries["C0000000B"]["follow"] == "stopped" and res.retire == ()
    gone = _resolve([], {"C0000000B": channel_entry(owed, absent_resolutions="1")})
    assert gone.entries["C0000000B"]["follow"] == "stopped"
    done = channel_entry(owed, removal="done")
    assert _resolve([_c("C0000000B", "ops", archived=True)], {"C0000000B": done}).entries == {}


def test_followed_channels_that_hold_no_walk_stay_small_at_the_highest_follow_limit() -> None:
    """Fails when an entry that reads nothing stores its walk keys: the sync state of a
    follow item at its limit would grow by megabytes, rewritten every turn."""
    cap = 5000  # the highest knowledge_source_follow_max_channels
    joined = [_c(f"C{n:08d}", f"chan-{n:05d}") for n in range(cap + 1000)]
    res = _resolve(joined, cap=cap)
    stored = {cid: stored_entry(e) for cid, e in res.entries.items()}
    size = len(json.dumps(stored))
    assert size < 1_000_000 and 2 * size < len(json.dumps(res.entries))
    assert {cid: channel_entry(e) for cid, e in stored.items()} == res.entries
    read = _reading("eng-api")
    assert "follow" not in stored_entry(channel_entry(read_from=NOW, name="design"))
    assert channel_entry(stored_entry(read)) == read  # a read channel keeps its walk
    assert stored_entry(channel_entry(_pending("ops"), origin="later")) == {
        "name": "ops",
        "follow": "pending_notice",
        "followed_since": NOW,
        "pending_since": NOW,
        "origin": "later",  # a later build's key is kept
    }


def test_a_channel_item_is_never_a_follow_entry() -> None:
    res = _resolve([_c("C0000000A", "eng-api")], explicit=frozenset({"C0000000A"}))
    assert res.entries == {} and res.pending == ()


def test_a_channel_that_was_private_comes_back_waiting_for_its_notice() -> None:
    entries = {
        "C0000000A": channel_entry(_reading("eng-api"), status="channel_private", removal="done")
    }
    confirmed = {"C0000000A": sf.Confirmation(NOW, NOTICE)}
    res = _resolve([_c("C0000000A", "eng-api")], entries, confirmed=confirmed, now=LATER)
    assert res.entries["C0000000A"]["follow"] == "pending_notice"
    assert res.pending == ("C0000000A",) and res.reading == ()


def test_a_confirmation_before_the_wait_began_reads_nothing() -> None:
    entries = {"C0000000B": _pending("ops", since=LATER)}
    res = _resolve(
        [_c("C0000000B", "ops")], entries, confirmed={"C0000000B": sf.Confirmation(NOW, NOTICE)}
    )
    assert res.entries["C0000000B"]["follow"] == "pending_notice"


def test_a_confirmation_of_a_notice_changed_since_reads_nothing_and_waits_from_now() -> None:
    """Fails when a channel confirmed for an older notice is read, or keeps the wait that
    confirmation settled, so no confirmation of the current notice is taken for it."""
    entries = {"C0000000B": _pending("ops")}
    confirmed = {"C0000000B": sf.Confirmation(NOW, NOTICE)}
    later = "2026-12-03T10:00:00+00:00"
    res = _resolve(
        [_c("C0000000B", "ops")], entries, confirmed=confirmed, notice="b" * 64, now=later
    )
    entry = res.entries["C0000000B"]
    assert (entry["follow"], entry["pending_since"]) == ("pending_notice", later)
    assert res.pending == ("C0000000B",) and res.reading == ()
    assert sf.pending_summary(res.entries, confirmed, sf.FollowItem(), "b" * 64)[0] == 1


def test_a_renamed_channel_is_named_again() -> None:
    res = _resolve([_c("C0000000A", "eng-platform")], {"C0000000A": _reading("eng-api")})
    assert res.renamed == {"C0000000A": "eng-platform"}
    assert res.entries["C0000000A"]["name"] == "eng-platform"


def test_stopped_entries_past_the_kept_bound_are_dropped_oldest_first() -> None:
    entries = {
        f"C{n:08d}": channel_entry(
            name=f"c{n}", follow="stopped", followed_since=f"2026-01-01T00:00:{n % 60:02d}+00:00"
        )
        for n in range(sf.FOLLOW_STOPPED_KEPT + 2)
    }
    res = _resolve([], entries)
    assert len(res.entries) == sf.FOLLOW_STOPPED_KEPT
    assert "C00000000" not in res.entries and "C00000060" not in res.entries


def test_an_entry_whose_copies_owe_their_privacy_removal_is_never_dropped() -> None:
    """Fails when the kept bound or an older source's channel no longer listed drops an
    entry whose privacy removal is unfinished: its copies would only be retired, and
    restorable."""
    entries = {
        f"C{n:08d}": channel_entry(
            name=f"c{n}",
            follow="stopped",
            followed_since=f"2026-01-02T00:{n // 60:02d}:{n % 60:02d}+00:00",
        )
        for n in range(sf.FOLLOW_STOPPED_KEPT)
    }
    first = "2026-01-01T00:00:00+00:00"
    owed = channel_entry(name="old", status="channel_private", followed_since=first)
    entries["C0000000A"] = channel_entry(owed, follow="stopped")
    entries["C0000000B"] = channel_entry(owed, follow="overlap")
    res = _resolve([], entries)
    assert res.entries["C0000000A"]["follow"] == "stopped"
    assert res.entries["C0000000B"]["follow"] == "stopped"
    assert len(res.entries) == sf.FOLLOW_STOPPED_KEPT + 2
    done = {cid: channel_entry(e, removal="done") for cid, e in res.entries.items()}
    assert {"C0000000A", "C0000000B"}.isdisjoint(_resolve([], done).entries)


def test_a_channel_left_out_before_it_was_read_is_dropped_by_the_listing_alone() -> None:
    """Fails when a never-read channel past the follow limit waits for a lookup, which
    holds a read channel's lookup back, or stops, which keeps an entry for no copies."""
    entries = {
        "C0000000A": channel_entry(name="eng-api", follow="follow_capped", followed_since=NOW),
        "C0000000B": channel_entry(_reading("ops"), follow="follow_capped"),
    }
    once = _resolve([], entries)
    assert once.entries["C0000000A"]["absent_resolutions"] == "1"
    assert once.entries["C0000000B"]["absent_resolutions"] == "0"  # its lookup is unread
    twice = _resolve([], dict(once.entries), looked_up={"C0000000B": sf.NOT_IN_CHANNEL})
    assert "C0000000A" not in twice.entries and twice.retire == ()
    assert sf.holds_copies(entries["C0000000B"]) and not sf.holds_copies(entries["C0000000A"])


def test_a_failed_resolution_still_reads_the_read_channels_the_listing_shows() -> None:
    """Fails when a resolution that failed after a listing pauses every followed channel,
    or reads one not read yet, one the follow item no longer matches or one stopped."""
    entries = {
        "C0000000A": _reading("eng-api"),
        "C0000000B": _pending("eng-ops"),
        "C0000000C": _reading("eng-social"),
        "C0000000D": _reading("eng-gone"),
        "C0000000E": _reading("eng-shut", status="channel_private"),
    }
    listing = [_c(cid, e["name"]) for cid, e in entries.items() if cid != "C0000000D"]
    follow = sf.FollowItem(include=("eng-*",), exclude=("eng-social",))
    assert sf.still_read(entries, listing, follow) == ("C0000000A",)
    assert sf.still_read(entries, [], follow) == ()


def test_pending_summary_counts_unsettled_waits_and_names_the_oldest() -> None:
    entries = {
        "C0000000A": _pending("eng-api", since=LATER),
        "C0000000B": _pending("ops", since=NOW),
        "C0000000C": _reading("docs"),
    }
    every = sf.FollowItem()
    assert sf.pending_summary(entries, {}, every, NOTICE) == (
        2,
        {"id": "C0000000B", "name": "ops", "since": NOW},
    )
    settled = {"C0000000B": sf.Confirmation(LATER, NOTICE)}
    assert sf.pending_summary(entries, settled, every, NOTICE) == (
        1,
        {"id": "C0000000A", "name": "eng-api", "since": LATER},
    )
    # A confirmation of a notice changed since starts nothing: the channel still waits.
    assert sf.pending_summary(entries, settled, every, "b" * 64)[0] == 2
    assert sf.pending_summary({}, {}, every, NOTICE) == (0, {})
    # A source of private channels keeps the waiting time alone.
    assert sf.pending_summary(entries, {}, every, NOTICE, named=False) == (2, {"since": NOW})
    assert sf.pending_summary({}, {}, every, NOTICE, named=False) == (0, {})


def test_a_waiting_channel_the_patterns_no_longer_match_waits_for_nothing_at_once() -> None:
    """Fails when the count, the list or the confirm check (`waits`) keeps a waiting
    channel a new exclude pattern matches until a resolution that lists it drops it, or
    leaves out one whose name no listing gave yet."""
    entries = {
        "C0000000A": _pending("eng-api", since=LATER),
        "C0000000B": _pending("eng-web", since=NOW),
        "C0000000C": _pending("", since=NOW),
    }
    follow = sf.FollowItem(include=("eng-*",), exclude=("eng-web",))
    assert sf.pending_summary(entries, {}, follow, NOTICE) == (
        2,
        {"id": "C0000000C", "name": "", "since": NOW},
    )
    # A stored value that is no entry is skipped.
    stored = {**entries, "C0000000D": "not an entry"}
    listed = sf.waiting({"slack_channels": stored}, follow, NOTICE)
    assert sorted(cid for _, cid, _ in listed) == ["C0000000A", "C0000000C"]
    assert [cid for cid, e in entries.items() if sf.waits(e, None, follow, NOTICE)] == [
        "C0000000A",
        "C0000000C",
    ]
    assert sf.waits(entries["C0000000B"], None, sf.FollowItem(), NOTICE)


def test_a_confirmation_starts_a_wait_only_for_the_current_notice() -> None:
    entry = _pending("ops")
    conf = sf.Confirmation(LATER, NOTICE)
    assert sf.starting(entry, conf, NOTICE) is conf
    assert sf.starting(entry, conf, "b" * 64) is None and sf.starting(entry, conf, "") is None
    assert sf.starting(entry, None, NOTICE) is None
    assert sf.starting(_pending("ops", since="2026-12-03T10:00:00+00:00"), conf, NOTICE) is None


def test_clearing_the_follow_state_resets_only_the_follow_keys_a_state_holds() -> None:
    """Fails when clearing adds a follow key the state does not hold: every turn recorded
    for a source that never had a follow item would store them all."""
    plain: dict[str, Any] = {"status": "ok"}
    sf.clear_follow_state(plain)
    assert plain == {"status": "ok"}
    stale = {"status": "ok", "follow_pending_count": 1, "follow_pending_oldest": {"id": "C0A"}}
    sf.clear_follow_state(stale)
    assert stale == {"status": "ok", "follow_pending_count": 0, "follow_pending_oldest": {}}


def test_each_cleared_follow_state_is_built_new() -> None:
    """Fails when the cleared values are shared: a write that changes one in place would
    change what every later removal and turn writes."""
    detail: dict[str, Any] = {"follow_confirmed": {"C0A": {}}, "follow_skipped": ["eng-api"]}
    sf.clear_follow_state(detail)
    detail["follow_confirmed"]["C0A"] = {}
    detail["follow_skipped"].append("eng-web")
    cleared = sf.cleared_state()
    assert (cleared["follow_confirmed"], cleared["follow_skipped"]) == ({}, [])


def test_a_source_with_a_propose_item_keeps_the_follow_keys_its_offers_read() -> None:
    """Fails when clearing the follow keys of a source that holds a propose item resets
    its confirmations or the lookup cursor: every turn would ask the same first missing
    read offers, and one past them that turned private would never be asked."""
    detail: dict[str, Any] = {
        "follow_confirmed": {"C0A": {"at": NOW, "notice_sha256": NOTICE}},
        "follow_lookup_cursor": "C0A",
        "follow_read": "ok",
    }
    sf.clear_follow_state(detail, proposing=True)
    assert detail == {
        "follow_confirmed": {"C0A": {"at": NOW, "notice_sha256": NOTICE}},
        "follow_lookup_cursor": "C0A",
        "follow_read": "",
    }
    kept = sf.cleared_state().keys() - sf.cleared_state(proposing=True).keys()
    assert kept == {"follow_confirmed", "follow_lookup_cursor"}


# ---- the propose item -------------------------------------------------------------------

RULES = sf.FollowItem(include=("eng-*",))


def _propose(
    public: list[sf.Candidate] | None,
    members: list[sf.Candidate] | None,
    entries: dict[str, dict[str, Any]] | None = None,
    *,
    rules: sf.FollowItem = RULES,
    held: frozenset[str] = frozenset(),
    room: int = 500,
    notice: str = NOTICE,
    looked_up: dict[str, str] | None = None,
    confirmed: dict[str, sf.Confirmation] | None = None,
    now: str = NOW,
) -> sf.Proposal:
    return sf.propose(
        public,
        members,
        entries or {},
        rules=rules,
        held=held,
        room=room,
        notice_sha256=notice,
        looked_up=looked_up or {},
        confirmed=confirmed or {},
        now=now,
    )


def _offer(name: str, since: str = NOW, follow: str = "proposed", **keys: str) -> dict[str, Any]:
    return channel_entry(
        name=name,
        follow=follow,
        origin=sf.PROPOSE,
        followed_since=since,
        proposed_since=since,
        **keys,
    )


PUBLIC = [
    _c("C1", "eng-a"),
    _c("C2", "eng-b"),
    _c("C3", "eng-c", shared=True),
    _c("C4", "ops"),
]


def test_public_unshared_matching_channels_are_offered_and_none_is_read() -> None:
    out = _propose(PUBLIC, [_c("C2", "eng-b")])
    assert out.read and out.proposed == ("C1", "C2")
    assert {cid: e["follow"] for cid, e in out.entries.items()} == {
        "C1": "proposed",
        "C2": "proposed",
    }
    assert all(
        e["origin"] == sf.PROPOSE and e["proposed_since"] == NOW for e in out.entries.values()
    )
    # The app is in eng-b, and still nothing of it is read before a confirmation.
    assert out.reading == () and out.retire == ()


def test_a_confirmed_offer_waits_for_the_app_then_reads_from_the_confirmation() -> None:
    entries = {"C1": _offer("eng-a")}
    confirmed = {"C1": sf.Confirmation(LATER, NOTICE)}
    waiting = _propose(None, [], entries, confirmed=confirmed, now=LATER)
    assert waiting.entries["C1"]["follow"] == "awaiting_member" and waiting.reading == ()
    assert waiting.entries["C1"]["in_channel"] == ""
    joined = _propose(None, [_c("C1", "eng-a")], waiting.entries, confirmed=confirmed)
    entry = joined.entries["C1"]
    assert joined.reading == ("C1",)
    assert entry["follow"] == "reading" and entry["read_from"] == LATER
    assert entry["confirmed_at"] == LATER and entry["origin"] == sf.PROPOSE


def test_a_confirmed_offer_the_app_is_in_reads_at_once_and_an_unconfirmed_one_waits() -> None:
    entries = {"C2": _offer("eng-b")}
    confirmed = {"C2": sf.Confirmation(LATER, NOTICE)}
    read = _propose(None, [_c("C2", "eng-b")], entries, confirmed=confirmed)
    assert read.entries["C2"]["follow"] == "reading" and read.reading == ("C2",)
    unconfirmed = _propose(None, [_c("C2", "eng-b")], entries)
    assert unconfirmed.entries["C2"]["follow"] == "proposed" and unconfirmed.reading == ()


def test_a_notice_changed_before_the_app_joined_sends_the_offer_back_to_its_notice() -> None:
    entries = {"C1": _offer("eng-a", follow="awaiting_member")}
    stale = {"C1": sf.Confirmation(LATER, "b" * 64)}
    out = _propose(None, [_c("C1", "eng-a")], entries, confirmed=stale, now=LATER)
    assert out.entries["C1"]["follow"] == "pending_notice"
    assert out.entries["C1"]["pending_since"] == LATER and out.reading == ()
    # Confirmed again for the current notice: read, the app being in it.
    again = {"C1": sf.Confirmation("2026-12-03T10:00:00+00:00", NOTICE)}
    read = _propose(None, [_c("C1", "eng-a")], out.entries, confirmed=again)
    assert read.entries["C1"]["follow"] == "reading"


def test_a_notice_changed_while_the_offer_waits_for_the_app_sends_it_back_at_once() -> None:
    """Fails when a confirmed offer the app is not in keeps waiting for the app under a
    confirmation the notice outlived: no answer would let an admin confirm it again
    before someone adds the app."""
    entries = {"C1": _offer("eng-a", follow="awaiting_member")}
    stale = {"C1": sf.Confirmation(LATER, "b" * 64)}
    detail = {
        "slack_channels": entries,
        "follow_confirmed": {"C1": {"at": LATER, "notice_sha256": "b" * 64}},
    }
    assert sf.awaits_confirmation(entries["C1"], stale["C1"], RULES, NOTICE)
    assert not sf.awaits_member(entries["C1"], stale["C1"], RULES, NOTICE)
    assert sf.confirmed_offer(detail)
    assert sf.awaiting_confirmation(detail, RULES, NOTICE) == [(NOW, "C1", "eng-a")]
    out = _propose(None, [], entries, confirmed=stale, now=LATER)
    entry = out.entries["C1"]
    assert (entry["follow"], entry["pending_since"]) == ("pending_notice", LATER)
    # Confirmed again before the app is added: it waits for the app once more.
    again = {"C1": sf.Confirmation("2026-12-03T10:00:00+00:00", NOTICE)}
    waits = _propose(None, [], out.entries, confirmed=again)
    assert waits.entries["C1"]["follow"] == "awaiting_member" and waits.reading == ()


def test_an_offer_back_to_its_notice_before_the_app_joined_is_kept_while_it_waits() -> None:
    """Fails when an offer that waits for its notice again, the app not in it, is counted
    missing from the app's channels and dropped, to be offered anew."""
    stale = {"C1": sf.Confirmation(LATER, "b" * 64)}
    turns = [f"2026-12-0{day}T10:00:00+00:00" for day in (3, 4, 5)]
    out = _propose(None, [], {"C1": _offer("eng-a")}, confirmed=stale, now=turns[0])
    for now in turns:
        out = _propose(PUBLIC[:1], [], out.entries, confirmed=stale, now=now)
        entry = out.entries["C1"]
        assert (entry["follow"], entry["absent_resolutions"]) == ("pending_notice", "0")
        assert entry["pending_since"] == turns[0]
        assert out.proposed == () and out.retire == ()


def test_no_public_listing_offers_and_drops_nothing_but_moves_confirmed_offers() -> None:
    entries = {"C1": _offer("eng-a"), "C9": _offer("eng-gone")}
    confirmed = {"C1": sf.Confirmation(LATER, NOTICE)}
    out = _propose(None, [_c("C1", "eng-a")], entries, confirmed=confirmed)
    assert out.proposed == () and set(out.entries) == {"C1", "C9"}
    assert out.entries["C1"]["follow"] == "reading"


@pytest.mark.parametrize("notice", [NOTICE, ""])
def test_an_unread_membership_or_notice_changes_nothing(notice: str) -> None:
    entries = {"C1": _offer("eng-a")}
    confirmed = {"C1": sf.Confirmation(LATER, NOTICE)}
    members = None if notice else [_c("C1", "eng-a")]
    out = _propose(PUBLIC, members, entries, confirmed=confirmed, notice=notice)
    assert not out.read and out.entries is entries and out.proposed == ()


def test_held_channels_are_never_offered_and_a_held_read_offer_s_copies_are_retired() -> None:
    """An offer not read yet leaves nothing to retire; a channel read from an offer that an
    older source takes leaves it the channel, and this source's copies are retired."""
    entries = {"C2": _offer("eng-b"), "C5": _offer("eng-e", follow="reading", confirmed_at=NOW)}
    public = [*PUBLIC, _c("C5", "eng-e")]
    out = _propose(public, [_c("C5", "eng-e")], entries, held=frozenset({"C1", "C2", "C5"}))
    assert out.proposed == () and out.entries == {}
    assert out.retire == ("C5",)


def test_a_confirmed_offer_starts_its_reading_only_within_the_room_left() -> None:
    """Fails when a confirmation starts a read the follow limit has no place for: the
    follow item's channels read or waiting keep their places, and the next turn would
    leave one of them out instead."""
    confirmed = {cid: sf.Confirmation(LATER, NOTICE) for cid in ("C1", "C2")}
    entries = {"C1": _offer("eng-a", follow="awaiting_member"), "C2": _offer("eng-b")}
    joined = [_c("C1", "eng-a"), _c("C2", "eng-b")]
    full = _propose(None, joined, entries, room=0, confirmed=confirmed)
    assert {cid: (e["follow"], e["in_channel"]) for cid, e in full.entries.items()} == {
        "C1": ("awaiting_member", "1"),
        "C2": ("awaiting_member", "1"),
    }
    assert full.reading == ()
    # One place frees: the first by name reads, the other still waits for one.
    one = _propose(None, joined, full.entries, room=1, confirmed=confirmed)
    assert one.reading == ("C1",) and one.entries["C2"]["follow"] == "awaiting_member"
    assert (one.entries["C1"]["read_from"], one.entries["C1"]["in_channel"]) == (LATER, "")
    # A read offer holds its place: a turn with the same room starts no second read.
    again = _propose(None, joined, one.entries, room=1, confirmed=confirmed)
    assert again.reading == ("C1",) and again.entries["C2"]["follow"] == "awaiting_member"


def test_a_read_offer_shared_then_unshared_waits_for_its_notice_again() -> None:
    """Fails when a read offer whose channel was shared, its copies removed, stays read
    and unread for good once the channel is unshared: its audience changed, so its
    members are told again before any read."""
    shared = _offer(
        "eng-a",
        follow="reading",
        read_from=NOW,
        confirmed_at=NOW,
        status="channel_external",
        removal="done",
    )
    still = _propose([_c("C1", "eng-a", shared=True)], [_c("C1", "eng-a")], {"C1": shared})
    assert still.entries["C1"]["follow"] == "reading" and still.proposed == ()
    out = _propose(PUBLIC[:1], [_c("C1", "eng-a")], still.entries, now=LATER)
    entry = out.entries["C1"]
    assert (entry["follow"], entry["pending_since"], entry["origin"]) == (
        "pending_notice",
        LATER,
        sf.PROPOSE,
    )
    assert out.reading == () and out.retire == ()
    # The confirmation it was read under does not read it again; a new one does.
    stale = {"C1": sf.Confirmation(NOW, NOTICE)}
    assert _propose(None, [_c("C1", "eng-a")], out.entries, confirmed=stale).reading == ()
    fresh = {"C1": sf.Confirmation("2026-12-03T10:00:00+00:00", NOTICE)}
    read = _propose(None, [_c("C1", "eng-a")], out.entries, confirmed=fresh)
    assert read.reading == ("C1",) and read.entries["C1"]["status"] == "ok"


def test_a_lower_limit_leaves_read_offers_out_in_name_order_their_copies_kept() -> None:
    """Fails when the offers read go on reading past the places left, which leaves the
    follow item's read channels out instead, when one left out loses its copies or its
    walk, or when it is not read again once a place frees."""
    entries = {
        cid: _offer(name, follow="reading", read_from=NOW, confirmed_at=NOW, walk_top="1.000100")
        for cid, name in (("C1", "eng-a"), ("C2", "eng-b"))
    }
    joined = [_c("C1", "eng-a"), _c("C2", "eng-b")]
    confirmed = {cid: sf.Confirmation(NOW, NOTICE) for cid in entries}
    one = _propose(None, joined, entries, room=1, confirmed=confirmed)
    assert {cid: e["follow"] for cid, e in one.entries.items()} == {
        "C1": "reading",
        "C2": "follow_capped",
    }
    assert one.reading == ("C1",) and one.retire == ()
    left_out = one.entries["C2"]
    assert sf.holds_copies(left_out) and (left_out["read_from"], left_out["walk_top"]) == (
        NOW,
        "1.000100",
    )
    none = _propose(None, joined, one.entries, room=0, confirmed=confirmed)
    assert none.reading == () and none.retire == ()
    assert {e["follow"] for e in none.entries.values()} == {"follow_capped"}
    back = _propose(None, joined, none.entries, room=2, confirmed=confirmed)
    assert back.reading == ("C1", "C2") and back.entries["C2"]["walk_top"] == "1.000100"
    # Its notice changed while it was left out: its members are told again first.
    changed = _propose(None, joined, none.entries, room=2, confirmed=confirmed, notice="b" * 64)
    assert changed.reading == ()
    assert {e["follow"] for e in changed.entries.values()} == {"pending_notice"}


def test_read_offers_left_out_keep_their_places_only_while_a_free_place_reads_them() -> None:
    """Fails when an offer left out by a lower limit, which a free place reads again, takes
    no place ahead of the follow item's waiting channels, or when one no free place reads
    again (not in the app's listing, shared, stopped, its notice changed) takes one."""
    read = {"read_from": NOW, "confirmed_at": NOW}
    entries = {
        "C1": _offer("eng-a", follow="reading", **read),
        "C2": _offer("eng-b", follow="follow_capped", **read),
        "C3": _offer("eng-c", follow="follow_capped", **read),
        "C4": _offer("eng-d", follow="follow_capped", **read),
        "C5": _offer("eng-e", follow="follow_capped", status="channel_private", **read),
        "C6": _offer("eng-f", follow="awaiting_member", in_channel="1"),
        "C7": _offer("eng-g", follow="follow_capped", **read),
    }
    joined = [
        _c("C1", "eng-a"),
        _c("C2", "eng-b"),
        _c("C3", "eng-c", shared=True),
        _c("C5", "eng-e"),
        _c("C6", "eng-f"),
        _c("C7", "eng-g"),
    ]
    confirmed = {cid: sf.Confirmation(NOW, NOTICE) for cid in entries}
    confirmed["C7"] = sf.Confirmation(NOW, "b" * 64)
    # The one read and eng-b, which a free place reads again, as `propose` does.
    assert sf.read_offer_places(entries, joined, confirmed, NOTICE) == 2
    back = _propose(None, joined, entries, room=2, confirmed=confirmed)
    assert back.reading == ("C1", "C2")
    assert sf.read_offer_places(entries, joined, confirmed, "") == 1


def test_a_read_offer_the_limit_left_out_takes_the_listing_s_status_once_shared() -> None:
    """Fails when a read offer the follow limit left out keeps its copies after its channel
    is shared with another organisation: no channel check reads it."""
    capped = _offer("eng-a", follow="follow_capped", read_from=NOW, confirmed_at=NOW)
    shared = [_c("C1", "eng-a", shared=True)]
    out = _propose(None, shared, {"C1": capped}, room=0, now=LATER)
    entry = out.entries["C1"]
    assert (entry["follow"], entry["status"], entry["stopped_at"]) == (
        "follow_capped",
        "channel_external",
        LATER,
    )
    confirmed = {"C1": sf.Confirmation(NOW, NOTICE)}
    assert _propose(None, shared, out.entries, room=1, confirmed=confirmed).reading == ()
    # Unshared, a listing sends it back to its notice, as a read one's.
    again = _propose(PUBLIC[:1], [_c("C1", "eng-a")], out.entries, room=1, now=LATER)
    assert again.entries["C1"]["follow"] == "pending_notice" and again.reading == ()


def test_offers_past_the_room_left_are_capped_in_name_order() -> None:
    public = [_c("C3", "eng-c"), _c("C1", "eng-a"), _c("C2", "eng-b")]
    out = _propose(public, [], room=2)
    assert out.proposed == ("C1", "C2") and out.capped_count == 1
    # The offers kept take their places first.
    kept = _propose(public, [], out.entries, room=2)
    assert kept.proposed == () and kept.capped_count == 1


def test_a_new_exclude_drops_an_offer_and_stops_a_read_channel() -> None:
    entries = {
        "C1": _offer("eng-a"),
        "C2": _offer("eng-b", follow="reading", confirmed_at=NOW, read_from=NOW),
    }
    rules = sf.FollowItem(include=("eng-*",), exclude=("eng-a", "eng-b"))
    out = _propose(PUBLIC, [_c("C2", "eng-b")], entries, rules=rules)
    assert "C1" not in out.entries
    assert out.entries["C2"]["follow"] == "stopped" and out.retire == ("C2",)


def test_a_read_offer_the_app_left_stops_after_two_resolutions_without_it() -> None:
    entries = {"C2": _offer("eng-b", follow="reading", confirmed_at=NOW, read_from=NOW)}
    left = {"C2": sf.NOT_IN_CHANNEL}
    once = _propose(None, [], entries, looked_up=left)
    assert once.entries["C2"]["follow"] == "reading" and once.retire == ()
    twice = _propose(None, [], once.entries, looked_up=left)
    assert twice.entries["C2"]["follow"] == "stopped" and twice.retire == ("C2",)


def test_an_offer_gone_from_the_public_listing_or_shared_is_dropped() -> None:
    entries = {"C3": _offer("eng-c"), "C7": _offer("eng-gone", follow="awaiting_member")}
    out = _propose(PUBLIC, [], entries)
    assert "C3" not in out.entries and "C7" not in out.entries


def test_the_offer_rules_read_their_waiting_and_confirmed_channels() -> None:
    proposed = _offer("eng-a")
    conf = sf.Confirmation(LATER, NOTICE)
    assert sf.awaits_confirmation(proposed, None, RULES, NOTICE)
    assert not sf.awaits_confirmation(proposed, conf, RULES, NOTICE)
    assert sf.awaits_member(proposed, conf, RULES, NOTICE)
    # A confirmation of an older notice leaves it waiting; another pattern drops it.
    assert sf.awaits_confirmation(proposed, sf.Confirmation(LATER, "b" * 64), RULES, NOTICE)
    assert not sf.awaits_confirmation(proposed, None, sf.FollowItem(include=("ops-*",)), NOTICE)
    # A follow item's waiting channel is never an offer, nor the other way round.
    assert not sf.awaits_confirmation(_pending("eng-a"), None, RULES, NOTICE)
    # A confirmed offer the app is in waits for a place once a turn left it waiting.
    assert sf.waits_for_a_place(_offer("eng-a", follow="awaiting_member", in_channel="1"))
    assert not sf.waits_for_a_place(_offer("eng-a", in_channel="1"))
    assert not sf.waits_for_a_place(_offer("eng-a", follow="awaiting_member"))
    waiting = _offer("eng-a", follow="pending_notice", pending_since=NOW)
    assert sf.waiting({"slack_channels": {"C1": waiting}}, RULES, NOTICE) == []
    assert sf.awaiting_confirmation({"slack_channels": {"C1": waiting}}, RULES, NOTICE) == [
        (NOW, "C1", "eng-a")
    ]


def test_an_offer_keeps_its_origin_and_age_in_the_stored_entry() -> None:
    stored = stored_entry(_offer("eng-a"))
    assert stored == {
        "name": "eng-a",
        "follow": "proposed",
        "origin": sf.PROPOSE,
        "followed_since": NOW,
        "proposed_since": NOW,
    }
    assert channel_entry(stored)["status"] == "ok"
    assert stored_entry(_offer("eng-a", in_channel="1"))["in_channel"] == "1"


def test_a_propose_item_is_parsed_once_with_an_include_and_on_a_public_source() -> None:
    item = {"type": "propose", "include": ["ENG-*", "eng-*"], "exclude": ["eng-x"]}
    assert parse_items("slack", [item]) == [
        {"type": "propose", "include": ["eng-*"], "exclude": ["eng-x"]}
    ]
    refused = [
        [{"type": "propose", "include": ["a-*"]}, {"type": "propose", "include": ["b-*"]}],
        [{"type": "propose", "include": [f"c{n}" for n in range(21)]}],
        [{"type": "propose", "include": ["x" * 101]}],
    ]
    for items in refused:
        with pytest.raises(BadConfigError):
            parse_items("slack", items)
    with pytest.raises(BadConfigError, match="private"):
        parse_items("slack", [item], private=True)
    # A follow item beside it is its own.
    both = parse_items("slack", [item, {"type": "follow", "include": ["eng-*"]}])
    assert [i["type"] for i in both] == ["propose", "follow"]


def test_a_propose_item_set_without_an_include_is_refused_and_one_removed_by_its_type() -> None:
    """Fails when an add or update sets a propose item that offers every public channel,
    or when a removal must repeat the item's patterns."""
    bare = parse_items("slack", [{"type": "propose"}])
    assert bare == [{"type": "propose", "include": [], "exclude": []}]
    with pytest.raises(BadConfigError, match=r"^add_items: a propose item's include"):
        require_propose_patterns([{"type": "channel", "id": "C1"}, *bare], "add_items")
    require_propose_patterns(parse_items("slack", [{"type": "propose", "include": ["a"]}]), "x")
