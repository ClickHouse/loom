"""The pure parts of the link target checks: an address's scheme and container, the stored
form of a source's declared unresolvable schemes, how holders settle a check, and the
check and tombstone rows a link version gives, at that version, the worker's state keys,
and its fence row."""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from server.core.errors import ValidationError
from server.knowledge.domain import link_checks
from server.knowledge.domain.link_checks import Holder, LinkEnd
from server.knowledge.store import link_checks as store

AT = datetime(2026, 12, 1, 12, 0)


def _end(to: str = "legacy://app/42", *, removed: bool = False) -> LinkEnd:
    return LinkEnd(
        org="acme",
        namespace="eng",
        owner_uri="kb://tracker/1",
        asserter="field:refs",
        relation="mentions",
        to_key=7,
        from_key=9,
        to_address=to,
        link_version=11,
        removed=removed,
        agent="sync",
        user_id="ana",
        session_id="-",
        actor="process:sync",
        source_class="derived",
    )


@pytest.mark.parametrize(
    ("address", "parts"),
    [
        ("legacy://app/42", ("legacy", "legacy://app")),
        ("Legacy://App/42", ("legacy", "Legacy://App")),
        ("issue://example/app/99?x=1#top", ("issue", "issue://example/app")),
        ("legacy://42", ("legacy", "legacy://42")),
        (
            "https://Docs.Example.com:8443/a/b.html",
            ("https://docs.example.com", "https://docs.example.com:8443/a"),
        ),
        ("http://user@example.com/x", ("https://example.com", "http://user@example.com")),
        ("http://example.com", ("https://example.com", "http://example.com")),
        ("entity:service/billing", ("entity", "entity:service")),
        # a scheme with no `//`, as a declared `Legacy:` is stored
        ("legacy:42", ("legacy", "legacy:42")),
        ("Mailto:ops@example.com?subject=x", ("mailto", "Mailto:ops@example.com")),
        ("urn:isbn:0451450523", ("urn", "urn:isbn:0451450523")),
        ("legacy:app/42", ("legacy", "legacy:app")),
        ("kb/notes/a.md", ("", "kb/notes")),
        ("notes/a:b.md", ("", "notes")),
        ("1x:42", ("", "1x:42")),
        ("a.md", ("", "a.md")),
    ],
)
def test_an_address_has_a_scheme_and_a_container(address: str, parts: tuple[str, str]) -> None:
    assert link_checks.address_parts(address) == parts


def test_a_malformed_web_host_reads_as_no_host() -> None:
    assert link_checks.address_parts("https://[::1/x")[0] == "https://"


@pytest.mark.parametrize(
    ("sent", "stored"),
    [
        ([" Legacy: ", "legacy://", "issue"], ("issue", "legacy")),
        (["http://Docs.Example.com", "https://docs.example.com://"], ("https://docs.example.com",)),
        (["svn+ssh", "x-tracker.v2"], ("svn+ssh", "x-tracker.v2")),
        ([], ()),
    ],
)
def test_declared_schemes_are_stored_lower_cased_sorted_and_once(
    sent: list[str], stored: tuple[str, ...]
) -> None:
    assert link_checks.parse_schemes(sent) == stored


@pytest.mark.parametrize(
    "bad", ["http", "https://", "https", "1legacy", "le gacy", "https://exa mple.com", "a" * 33, ""]
)
def test_a_value_that_is_no_scheme_or_site_is_refused_by_its_path(bad: str) -> None:
    with pytest.raises(ValidationError) as e:
        link_checks.parse_schemes(["issue", bad])
    assert e.value.extra == {"reason": "bad_scheme", "field": "profile.unresolvable_schemes[1]"}


def test_holders_settle_a_check() -> None:
    assert link_checks.settle([]) == ("unresolved", (), False)
    held = [Holder("ops", False), Holder("eng", False), Holder("eng", False)]
    assert link_checks.settle(held) == ("resolved", ("eng", "ops"), False)
    # a mirror resolves the target but is never named
    assert link_checks.settle([Holder("mirror-x", True)]) == ("resolved", (), True)
    many = [Holder(f"ns{i:02d}", False) for i in range(link_checks.HOLDERS_MAX + 4)]
    _, holders, _ = link_checks.settle(many)
    assert holders == tuple(f"ns{i:02d}" for i in range(link_checks.HOLDERS_MAX))


def test_a_person_target_gets_no_check() -> None:
    assert not link_checks.checked_target("entity:person/ana")
    assert link_checks.checked_target("entity:service/billing")
    assert link_checks.checked_target("legacy://app/42")


def test_a_check_row_copies_the_link_and_takes_its_version() -> None:
    row = link_checks.check_row(
        _end(), source_name="tracker", state="resolved", holders=("eng",), mirrored=True, at=AT
    )
    assert tuple(row) == store.COLUMNS
    assert row["scheme"] == "legacy"
    assert row["container"] == "legacy://app"
    assert (row["state"], row["holders"], row["mirrored"], row["removed"]) == (
        "resolved",
        ["eng"],
        1,
        0,
    )
    assert (row["link_version"], row["user_id"], row["actor"], row["source_class"]) == (
        11,
        "ana",
        "process:sync",
        "derived",
    )
    # the link's own order, whatever clock the insert meets
    assert row["version"] == 11
    assert link_checks.check_key(row) == (
        "tracker",
        "kb://tracker/1",
        "field:refs",
        "mentions",
        7,
        9,
    )


def test_a_retracted_link_gets_a_tombstone() -> None:
    row = link_checks.tombstone_row(_end(removed=True), source_name="tracker", at=AT)
    assert (row["state"], row["holders"], row["mirrored"], row["removed"], row["version"]) == (
        "unresolved",
        [],
        0,
        1,
        11,
    )


def test_the_link_end_cursors_come_back_from_their_json() -> None:
    end = _end()
    assert end.link_key() == ("kb://tracker/1", "field:refs", "mentions", 7, 9)
    assert end.cursor() == (11, "kb://tracker/1", "field:refs", "mentions", 7, 9)
    check = ("tracker", *end.link_key())
    # the cursor row keeps them as JSON
    link, tail, kept = json.loads(json.dumps([end.link_key(), end.cursor(), check]))
    assert link_checks.stored_link_key(link) == end.link_key()
    assert link_checks.stored_tail_key(tail) == end.cursor()
    assert link_checks.stored_check_key(kept) == check


@pytest.mark.parametrize("org", ["acme", "acme/x", 'ac"me'])
def test_an_orgs_state_keys_share_a_prefix_no_other_org_has(org: str) -> None:
    keys = {link_checks.cursor_key(org, "eng"), link_checks.fence_key(org, "eng")}
    assert len(keys) == 2
    assert all(k.startswith(link_checks.org_prefix(org)) for k in keys)
    other = link_checks.cursor_key(f"{org}/y", "eng")
    assert not other.startswith(link_checks.org_prefix(org))


def test_the_fence_names_each_item_once_and_gives_every_key_back() -> None:
    head = ("tracker", "kb://tracker/1", "field:refs", "mentions")
    keys = [(*head, 7, 9), ("wiki", "kb://wiki/2", "field:refs", "mentions", 7, 3), (*head, 8, 9)]
    value = link_checks.fence_value(keys)
    assert value == [
        [*head, [[7, 9], [8, 9]]],
        ["wiki", "kb://wiki/2", "field:refs", "mentions", [[7, 3]]],
    ]
    # the cursor row keeps it as JSON
    assert sorted(link_checks.fence_keys(json.loads(json.dumps(value)))) == sorted(keys)
