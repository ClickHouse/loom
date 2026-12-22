"""The credential inventory's rules (`server/identity/domain/credentials.py`): who a row is
listed to, what of it each reader sees, the age a row is marked overdue at, and the cursor
of a page."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta

import pytest

from server.core.sealed_columns import SealedColumn
from server.identity.domain.credentials import (
    USES_SHOWN,
    Cursor,
    Reach,
    Row,
    Use,
    View,
    age_days,
    age_start,
    bot_roles_in_view,
    credential_id,
    cursor_json,
    cut_uses,
    decode_cursor,
    encode_cursor,
    listed,
    namespaces_of,
    overdue,
    stored_time,
    verified_at,
)

NOW = datetime(2026, 1, 10, tzinfo=UTC)
PLATFORM = View(org_wide=True, platform=True, admits=lambda ns: ns != "hidden")
ORG_ADMIN = View(org_wide=True, platform=False, admits=lambda ns: ns != "r")
NS_ADMIN = View(org_wide=False, platform=False, admits=lambda ns: ns == "n")
UNTOLD = View(org_wide=True, platform=False, admits=None)
NOBODY = View(org_wide=False, platform=False, admits=lambda _: False)


def row(**over: object) -> Row:
    base: dict[str, object] = {
        "source": "loom.knowledge_sources.credential_enc",
        "key": ("acme", "r", "s"),
        "kind": "source",
        "org": "acme",
        "owner_scope": "namespace",
        "namespace": "r",
    }
    return Row(**(base | over))  # type: ignore[arg-type]


DEPLOYMENT = row(kind="signing_key", owner_scope="deployment", namespace="", org="")
ORG_ROW = row(
    kind="connected_account",
    owner_scope="org",
    namespace="",
    uses=(Use("source", "r", "a"), Use("source", "n", "b")),
)
IN_R = row()
IN_N = row(namespace="n")
BOT = row(
    kind="bot_key",
    owner_scope="org",
    namespace="",
    owner="b",
    uses=(Use("bot_role", "r", "b", role="writer"), Use("bot_role", "n", "b", role="viewer")),
)
UNUSED = row(kind="connected_account", owner_scope="org", namespace="")
# Consents of bot b: on r alone, and on r and n.
CONSENT_R = row(kind="delegation", owner_scope="org", namespace="", uses=(Use("bot", "r", "b"),))
CONSENT_RN = row(
    kind="delegation",
    owner_scope="org",
    namespace="",
    uses=(Use("bot", "r", "b"), Use("bot", "n", "b")),
)


@pytest.mark.parametrize(
    ("credential", "view", "shown"),
    [
        (DEPLOYMENT, PLATFORM, True),
        (DEPLOYMENT, ORG_ADMIN, False),
        (DEPLOYMENT, NS_ADMIN, False),
        (ORG_ROW, ORG_ADMIN, True),
        (ORG_ROW, NS_ADMIN, True),  # through its use in n
        (ORG_ROW, NOBODY, False),
        (UNUSED, ORG_ADMIN, True),
        (UNUSED, NS_ADMIN, False),
        (IN_R, ORG_ADMIN, False),  # r is hidden from it
        (IN_R, PLATFORM, True),
        (IN_R, NS_ADMIN, False),
        (IN_N, NS_ADMIN, True),
        (BOT, ORG_ADMIN, True),
        (BOT, PLATFORM, True),
        (BOT, NS_ADMIN, False),  # never to a namespace admin, whatever its roles name
        (IN_N, UNTOLD, False),
        (UNUSED, UNTOLD, True),
        # A consent reaches a reader through its namespaces alone.
        (CONSENT_R, ORG_ADMIN, False),  # r is hidden from it
        (CONSENT_RN, ORG_ADMIN, True),
        (CONSENT_R, PLATFORM, True),
        (CONSENT_R, NS_ADMIN, False),
        (CONSENT_RN, NS_ADMIN, True),
        (CONSENT_RN, UNTOLD, False),
    ],
)
def test_who_a_row_is_listed_to(credential: Row, view: View, shown: bool) -> None:
    assert listed(credential, view) is shown


def test_the_cut_keeps_only_the_uses_and_scope_inside_the_view() -> None:
    """Fails when a use, a scope entry or a count from outside the view reaches the reader."""
    seen = cut_uses(
        row(
            kind="connected_account",
            owner_scope="org",
            namespace="",
            uses=(Use("source", "r", "a"), Use("source", "n", "b")),
            scope=(Reach("", "read"), Reach("r", "x")),
        ),
        NS_ADMIN,
    )
    assert seen.uses == (Use("source", "n", "b"),)
    assert seen.scope == ()  # the org's scope is an org-wide reader's
    assert seen.uses_total == 1
    by_org_admin = cut_uses(ORG_ROW, ORG_ADMIN)
    assert by_org_admin.uses == (Use("source", "n", "b"),) and by_org_admin.uses_total == 1


def test_a_use_outside_the_view_changes_nothing_in_the_answer() -> None:
    more = row(
        kind="connected_account",
        owner_scope="org",
        namespace="",
        uses=(*ORG_ROW.uses, Use("source", "r", "c", verified_at=NOW)),
    )
    assert cut_uses(more, NS_ADMIN) == cut_uses(ORG_ROW, NS_ADMIN)
    assert verified_at(cut_uses(more, NS_ADMIN)) is None


def test_an_untold_view_shows_no_use_and_no_scope() -> None:
    seen = cut_uses(
        row(
            kind="connected_account",
            owner_scope="org",
            namespace="",
            uses=ORG_ROW.uses,
            scope=(Reach("", "read"),),
        ),
        UNTOLD,
    )
    assert (seen.uses, seen.scope, seen.uses_total) == ((), (), 0)


def test_a_bot_keys_roles_are_every_one_for_a_platform_admin_and_the_views_for_an_org_admin() -> (
    None
):
    roles = [("r", "writer"), ("n", "viewer")]
    assert bot_roles_in_view(roles, PLATFORM) == roles
    assert bot_roles_in_view(roles, ORG_ADMIN) == [("n", "viewer")]
    assert bot_roles_in_view(roles, UNTOLD) == []
    assert [u.namespace for u in cut_uses(BOT, PLATFORM).uses] == ["r", "n"]
    assert [u.namespace for u in cut_uses(BOT, ORG_ADMIN).uses] == ["n"]
    untold_platform = View(org_wide=True, platform=True, admits=None)
    assert [u.role for u in cut_uses(BOT, untold_platform).uses] == ["writer", "viewer"]


def test_a_rows_uses_are_shown_up_to_their_bound_and_counted_in_full() -> None:
    many = row(
        kind="connected_account",
        owner_scope="org",
        namespace="",
        uses=tuple(Use("source", "n", f"s{i}") for i in range(USES_SHOWN + 5)),
    )
    seen = cut_uses(many, NS_ADMIN)
    assert len(seen.uses) == USES_SHOWN and seen.uses_total == USES_SHOWN + 5


def test_the_newest_verification_inside_the_view_is_the_rows() -> None:
    earlier, later = NOW - timedelta(days=2), NOW - timedelta(days=1)
    r = row(
        uses=(
            Use("source", "r", "a", verified_at=earlier),
            Use("source", "n", "b", verified_at=later),
        )
    )
    assert verified_at(r) == later
    assert verified_at(cut_uses(r, NS_ADMIN)) == later
    assert verified_at(row()) is None


def test_the_namespaces_a_row_asks_the_view_about() -> None:
    assert namespaces_of(ORG_ROW) == {"r", "n"}
    assert namespaces_of(IN_R) == {"r"}
    assert namespaces_of(DEPLOYMENT) == set()


@pytest.mark.parametrize(
    ("age", "limit", "marked"),
    [(30, 30, False), (31, 30, True), (400, 0, False), (None, 30, False), (0, 1, False)],
)
def test_a_row_is_overdue_only_past_the_limit(age: int | None, limit: int, marked: bool) -> None:
    assert overdue(age, limit) is marked


def test_the_age_counts_whole_days_and_none_without_a_start() -> None:
    assert age_days(NOW - timedelta(days=40, hours=5), NOW) == 40
    assert age_days(None, NOW) is None
    assert age_days(NOW + timedelta(hours=1), NOW) == 0


def test_the_id_is_stable_and_derived_from_where_the_row_is_kept() -> None:
    a = credential_id("loom.code_repos.github_token_enc", ("acme", "repo-a"))
    assert a == credential_id("loom.code_repos.github_token_enc", ("acme", "repo-a"))
    assert a != credential_id("loom.code_repos.github_token_enc", ("acme", "repo-b"))
    assert a != credential_id("loom.qa_sources.password_enc", ("acme", "repo-a"))
    assert len(a) == 24 and int(a, 16) >= 0


def test_the_age_starts_where_the_list_and_the_hourly_count_both_read_it() -> None:
    """From the entry's own column when it names one, a zero time read as none; else from
    the value's token head."""
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    head = "gAAAAABpYYyg"  # a token's first 12 characters: version byte, then its time
    connected = SealedColumn("loom.a", "c", "p", ("org",), kind="connected_account", age_from="at")
    sealed = SealedColumn("loom.t", "c", "p", ("org",), kind="repository")
    assert age_start(connected, {"age_from": NOW, "head": head}) == NOW
    assert age_start(connected, {"age_from": epoch, "head": head}) is None
    assert age_start(connected, {"age_from": None, "head": head}) is None
    assert age_start(sealed, {"age_from": None, "head": head}) == stored_time(
        datetime.fromtimestamp(0x6961_8CA0, UTC)
    )
    assert age_start(sealed, {"head": ""}) is None
    assert stored_time(NOW.replace(tzinfo=None)) == NOW and stored_time("2026-01-01") is None


def test_the_cursor_round_trips_and_refuses_any_other_text() -> None:
    c = Cursor("loom.knowledge_sources.credential_enc", ("acme", "team", "wiki"), "org", "acme")
    assert decode_cursor(cursor_json(encode_cursor(c))) == c
    # JSON nested past the parser's recursion limit is no cursor either.
    nested = base64.urlsafe_b64encode(b"[" * 100_000).decode()
    for bad in ("", "not-base64!", encode_cursor(c)[:-3] + "%%%", "eyJpIjogLTF9", "W10", nested):
        with pytest.raises(ValueError, match="not a cursor"):
            decode_cursor(cursor_json(bad))
