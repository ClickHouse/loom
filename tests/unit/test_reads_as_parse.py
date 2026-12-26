"""How a source's `reads_as` mapping and a bot's identity labels are checked: a mapping
of 1 to 16 labels, each to 1 to 32 principals of at most 256 characters, `user:<email>`
or `group:<name>`, trimmed and lower-cased; a bot's labels, each named once. Pure."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import bot_flags, machines
from server.auth.bot_flags import NO_FLAGS, BotFlags
from server.core.errors import BadConfigError
from server.identity.app import account_admin
from server.knowledge.domain.sources import (
    group_of,
    mapped_groups,
    mapped_users,
    parse_reads_as,
    reads_as_added,
    user_of,
)

_KEY = machines.generate_key()[1].decode()


def test_a_mapping_comes_back_trimmed_lower_cased_distinct_and_sorted() -> None:
    assert parse_reads_as(
        {
            "support": [" User:Ann@Example.com ", "group:Eng", "group:eng"],
            "billing": ["user:bob@example.com"],
        }
    ) == {
        "billing": ("user:bob@example.com",),
        "support": ("group:eng", "user:ann@example.com"),
    }
    assert parse_reads_as({}) == {}


@pytest.mark.parametrize(
    "value",
    [
        ["support"],
        {"Support": ["group:eng"]},
        {"-support": ["group:eng"]},
        {"s" * 65: ["group:eng"]},
        {"support": []},
        {"support": "group:eng"},
        {"support": [f"group:g{i}" for i in range(33)]},
        {"support": ["team:eng"]},
        {"support": ["user:ann"]},
        {"support": ["group:"]},
        {"support": ["group:two words"]},
        {"support": ["group:" + "g" * 256]},
        {"support": [7]},
        {f"l{i}": ["group:eng"] for i in range(17)},
    ],
)
def test_a_mapping_outside_its_bounds_is_refused(value: Any) -> None:
    with pytest.raises(BadConfigError, match="reads_as"):
        parse_reads_as(value)


def test_a_mapping_at_its_limits_is_kept() -> None:
    labels = {f"l{i}": ["group:eng"] for i in range(16)}
    assert len(parse_reads_as(labels)) == 16
    named = [f"group:g{i:02}" for i in range(32)]
    assert parse_reads_as({"support": named}) == {"support": tuple(named)}
    longest = "group:" + "g" * 250
    assert parse_reads_as({"s" * 64: [longest]}) == {"s" * 64: (longest,)}


@pytest.mark.parametrize(
    "principal",
    ["sa:triage", "everyone", "anyone", "ann@example.com", "eng", "domain:example.com"],
)
def test_a_principal_of_another_kind_is_refused(principal: str) -> None:
    with pytest.raises(BadConfigError, match="user:<email> or group:<name>"):
        parse_reads_as({"support": [principal]})


def _bot(**changes: Any) -> machines.Machine:
    return account_admin.bot_from(
        name="triage", org="acme", namespace_roles=["docs=viewer"], public_key_pem=_KEY, **changes
    )


def test_a_mapping_names_its_users_and_groups_apart() -> None:
    mapping = {"desk": ("group:eng", "user:ann@example.com"), "ops": ("user:svc@example.com",)}
    assert (user_of("user:ann@example.com"), user_of("group:eng")) == ("ann@example.com", "")
    assert (group_of("group:eng"), group_of("user:ann@example.com")) == ("eng", "")
    assert mapped_users(mapping) == {"ann@example.com", "svc@example.com"}
    assert mapped_groups(mapping) == {"eng"}
    assert mapped_users({}) == mapped_groups({}) == frozenset()


def test_what_a_mapping_adds_is_each_label_s_principals_the_held_one_lacks() -> None:
    """Fails when a kept or removed principal counts as added, so a narrowing would need a
    dry run, or an added one under a label the held mapping lacks is missed."""
    held = {"desk": ("group:eng", "user:ann@example.com")}
    assert reads_as_added({"desk": ("group:eng",)}, held) == {}
    assert reads_as_added({}, held) == {}
    assert reads_as_added(
        {"desk": ("group:eng", "group:ops"), "ops": ("user:ann@example.com",)}, held
    ) == {"desk": ("group:ops",), "ops": ("user:ann@example.com",)}


def test_a_bot_declares_its_labels_on_its_row() -> None:
    bot = _bot(reads_as=["support", "billing.eu"])
    assert bot["reads_as"] == ["support", "billing.eu"]
    assert bot_flags.from_row(bot).reads_as == ("support", "billing.eu")
    assert bot_flags.to_claim(bot_flags.from_row(bot)) is None  # never in its token
    assert _bot()["reads_as"] == []


@pytest.mark.parametrize(
    ("labels", "said"),
    [
        (["Support"], "lower-case letters"),
        (["s" * 65], "lower-case letters"),
        (["support", "support"], "named once"),
        ([f"l{i}" for i in range(17)], "at most 16"),
    ],
)
def test_a_bot_label_outside_its_rule_is_refused(labels: list[str], said: str) -> None:
    with pytest.raises(ValueError, match=said):
        _bot(reads_as=labels)


def test_a_replace_that_leaves_out_a_label_names_it_as_the_cli_takes_it() -> None:
    old = BotFlags(reads_as=("support", "billing"))
    assert bot_flags.dropped(old, NO_FLAGS) == ("--reads-as support", "--reads-as billing")
    assert bot_flags.dropped(old, BotFlags(reads_as=("billing",))) == ()
