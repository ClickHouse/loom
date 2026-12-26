"""A repository's audience grants: their spellings, the digest of an operator entry's value,
the compare-and-set an operator entry is applied by, and the row loom.code_repo_audience
is written whole from."""

from __future__ import annotations

import pytest

from server.code.domain.audience import (
    NOTHING,
    AudienceGrantsError,
    Decision,
    Local,
    Stored,
    config_decision,
    entry_digest,
    parse_audience_grants,
)
from server.code.store.index import code_repo_audience as store
from tests.unit.schema_ddl import column_names


def test_grants_are_folded_sorted_and_kept_once() -> None:
    assert parse_audience_grants([" Group:Eng ", "public", "group:eng", "PUBLIC"]) == (
        "group:eng",
        "public",
    )
    assert parse_audience_grants([]) == ()


def test_everyone_is_refused_with_its_own_reason() -> None:
    with pytest.raises(AudienceGrantsError) as e:
        parse_audience_grants(["everyone"])
    assert e.value.reason == "audience_grants_everyone"


@pytest.mark.parametrize("value", ["eng", "user:ada", "group:", "group:a b", "group:a/b"])
def test_another_spelling_is_refused(value: str) -> None:
    with pytest.raises(AudienceGrantsError) as e:
        parse_audience_grants([value])
    assert e.value.reason == "audience_grants_spelling"


def test_a_bare_name_is_answered_with_the_group_spelling() -> None:
    with pytest.raises(AudienceGrantsError, match="group:eng"):
        parse_audience_grants(["eng"])


def test_more_than_sixteen_are_refused() -> None:
    sixteen = [f"group:g{i}" for i in range(16)]
    assert len(parse_audience_grants(sixteen)) == 16
    # a repeat is not another grant
    assert len(parse_audience_grants([*sixteen, "GROUP:g0"])) == 16
    with pytest.raises(AudienceGrantsError) as e:
        parse_audience_grants([*sixteen, "group:g16"])
    assert e.value.reason == "audience_grants_too_many"


def test_the_digest_names_the_entry_and_its_value() -> None:
    one = entry_digest("acme", "app", ("group:eng",))
    assert one == entry_digest("acme", "app", ("group:eng",))
    assert len(one) == 64
    assert one != entry_digest("acme", "app", ("public",))
    assert one != entry_digest("acme", "lib", ("group:eng",))
    assert entry_digest("acme", "app", None) != entry_digest("acme", "app", ())


def _local(grants: tuple[str, ...] | None, generation: int) -> Local:
    return Local(grants, generation, entry_digest("acme", "app", grants))


def _stored(grants: tuple[str, ...], source: str, generation: int) -> Stored:
    digest = entry_digest("acme", "app", grants) if source == "config" else ""
    return Stored(grants, source, generation, digest)  # type: ignore[arg-type]


ENG = ("group:eng",)
ENG_PUBLIC = ("group:eng", "public")
OPS = ("group:ops",)


@pytest.mark.parametrize(
    ("local", "stored", "decision"),
    [
        # an entry that sets no key
        (_local(None, 3), None, NOTHING),
        (_local(None, 3), _stored(ENG, "op", 1), NOTHING),
        (_local(None, 3), _stored(ENG, "op", 5), NOTHING),
        (_local(None, 2), _stored(ENG, "config", 3), NOTHING),
        # the key released: the maintainers own the value again, with none
        (_local(None, 3), _stored(ENG, "config", 3), Decision((), "op", 3)),
        (_local(None, 4), _stored(ENG, "config", 3), Decision((), "op", 4)),
        # an entry that sets the key, over no row or an older generation
        (_local(ENG, 0), None, Decision(ENG, "config", 0, entry_digest("acme", "app", ENG))),
        (
            _local(ENG_PUBLIC, 4),
            _stored(ENG, "config", 3),
            Decision(ENG_PUBLIC, "config", 4, entry_digest("acme", "app", ENG_PUBLIC)),
        ),
        (
            _local(ENG, 4),
            _stored(OPS, "op", 3),
            Decision(ENG, "config", 4, entry_digest("acme", "app", ENG)),
        ),
        # the value the configuration already stored, at a newer generation: the row
        # takes that generation, so an older configuration never takes it back
        (
            _local(ENG, 4),
            _stored(ENG, "config", 3),
            Decision(ENG, "config", 4, entry_digest("acme", "app", ENG)),
        ),
        # an older configuration during a rollout
        (_local(ENG_PUBLIC, 2), _stored(ENG, "config", 3), NOTHING),
        # the same generation and value
        (_local(ENG, 3), _stored(ENG, "config", 3), NOTHING),
        # the same generation, another value: only what both allow
        (
            _local(ENG, 3),
            _stored(ENG_PUBLIC, "config", 3),
            Decision(ENG, "config", 3, entry_digest("acme", "app", ENG_PUBLIC), drift=True),
        ),
        (_local(ENG_PUBLIC, 3), _stored(ENG, "config", 3), Decision(None, drift=True)),
        (
            _local(OPS, 3),
            _stored(ENG, "config", 3),
            Decision((), "config", 3, entry_digest("acme", "app", ENG), drift=True),
        ),
        # a maintainer's row at the generation the key was added at
        (_local(ENG, 3), _stored(ENG_PUBLIC, "op", 3), Decision(ENG, "op", 3, "", drift=True)),
        (_local(ENG_PUBLIC, 3), _stored(ENG, "op", 3), Decision(None, drift=True)),
    ],
)
def test_the_compare_and_set_of_an_operator_entry(
    local: Local, stored: Stored | None, decision: Decision
) -> None:
    assert config_decision(local, stored) == decision


def test_a_row_is_written_whole_and_newer_than_the_last() -> None:
    first = store.new_row(
        "acme", "app", ["public", "group:eng"], source="config", generation=4, digest="d"
    )
    second = store.new_row("acme", "app", [], source="op", generation=4, digest="")
    assert set(first) == set(column_names("code_repo_audience"))
    assert first["audience_grants"] == ["group:eng", "public"]
    assert second["version"] > first["version"]
    assert store.stored(first) == Stored(("group:eng", "public"), "config", 4, "d")
    assert store.stored({**second, "source": "anything"}).source == "op"
