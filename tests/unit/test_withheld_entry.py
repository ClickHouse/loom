"""Who reads a row kept for a writer with no person (`label_scope.entry_admitted` and the
statement `_admitted_sql` renders): the kept entry of a writer identity,
`user:<identity>#kept`, is held by a request of that writer identity alone, under any
audience, and never by a person who reads as it, nor erased with a user spelled like it."""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import WRITER_IDENTITY_PATTERN, AdmitContext, LabelScope
from server.erasure.store import steps_labels, steps_pg

ORG = "acme"
BOT_B = label_scope.kept_entry("bot:sa:b")
TOKEN = label_scope.kept_entry("tok:jti-1")
SESSION = label_scope.kept_entry("ses:s-1")
WITHHELD = (BOT_B, TOKEN, SESSION)


def _ctx(writer: str = "", reader: str = "", bot: str = "", audience: str = "") -> AdmitContext:
    return AdmitContext(
        frozenset({"r1#0"}), reader=reader, bot=bot, audience=audience, writer=writer
    )


def _sql_admits(entries: tuple[str, ...], ctx: AdmitContext) -> bool:
    """What the rendered statement answers for a set of `entries`, from the values it
    binds: each entry a namespace held, an exact person entry, or one under the prefix."""
    params: dict[str, Any] = {}
    scope = LabelScope(
        targets=("c",), shadows={"c~derived": tuple(range(1, 1_002))}, org=ORG, admit=ctx
    )
    label_scope.namespaces_sql(scope, params)
    allowed, exact, prefix = params["ls_l0_a"], params["ls_l0_a_pe"], params["ls_l0_a_pp"]
    return all(e in allowed or e in exact or (prefix and e.startswith(prefix)) for e in entries)


@pytest.mark.parametrize("audience", ["", "user:p1", "group:g"])
@pytest.mark.parametrize(
    ("ctx", "held"),
    [
        pytest.param(_ctx("bot:sa:b", bot="sa:b"), {BOT_B}, id="the bot"),
        pytest.param(_ctx("bot:sa:c", bot="sa:c"), set(), id="another bot"),
        pytest.param(_ctx("tok:jti-1"), {TOKEN}, id="the token"),
        pytest.param(_ctx("tok:jti-2"), set(), id="another token"),
        pytest.param(_ctx("ses:s-1", reader="p1"), {SESSION}, id="the session"),
        pytest.param(_ctx("", reader="p1"), set(), id="a person with no writer identity"),
    ],
)
def test_a_writer_identitys_kept_entry_is_held_by_that_writer_alone(
    ctx: AdmitContext, held: set[str], audience: str
) -> None:
    ctx = AdmitContext(ctx.allowed, ctx.reader, ctx.bot, audience, ctx.writer)
    assert {e for e in WITHHELD if label_scope.entry_admitted(e, ctx)} == held
    for entry in WITHHELD:
        assert _sql_admits(("r1#0", entry), ctx) is (entry in held)


def test_a_person_named_like_a_writer_identity_does_not_read_it() -> None:
    ctx = _ctx(reader="bot:sa:b")
    assert not label_scope.entry_admitted(BOT_B, ctx)
    assert not _sql_admits(("r1#0", BOT_B), ctx)
    assert label_scope.is_writer_entry(BOT_B) and not label_scope.is_writer_entry("user:p1#kept")


def test_two_writer_identities_key_their_answers_apart() -> None:
    """Fails when two requests that read the same namespaces as nobody share a cache key
    though each statement admits its own writer identity's kept rows alone: a cached
    answer would serve one writer's kept rows to the other."""

    def scope(ctx: AdmitContext) -> LabelScope:
        return LabelScope(targets=("c",), shadows={"c~derived": (1,)}, org=ORG, admit=ctx)

    writers = [_ctx("tok:jti-1"), _ctx("tok:jti-2"), _ctx("bot:sa:b", bot="sa:b"), _ctx()]
    assert len({scope(c).cache_key for c in writers}) == len(writers)
    assert scope(_ctx("tok:jti-1")).cache_key == scope(_ctx("tok:jti-1")).cache_key


def test_the_row_needs_its_namespaces_too() -> None:
    ctx = AdmitContext(frozenset(), writer="tok:jti-1")
    assert not label_scope.set_admitted(["r1#0", TOKEN], ctx)
    assert label_scope.set_admitted([TOKEN], ctx)


def test_a_user_erasure_leaves_a_writer_identitys_kept_entry() -> None:
    """Fails when the person erasure's label set match, in ClickHouse or Postgres, takes
    the kept entry of a writer identity for that of a user spelled like it (`bot:<family>`),
    so erasing that user would leave the writer's withheld rows unreadable."""
    spelled = re.compile(WRITER_IDENTITY_PATTERN)
    for entry in WITHHELD:
        assert label_scope.is_writer_entry(entry)
        assert spelled.match(label_scope.person_of(entry))
    assert not spelled.match("p1@example.com") and not spelled.match("robot:x")
    ch_guard = (
        "AND NOT (endsWith(lowerUTF8(e), '#kept')"
        f" AND match(substring(lowerUTF8(e), 6), '{WRITER_IDENTITY_PATTERN}'))"
    )
    folded = 'lower(e.v COLLATE "C")'
    pg_guard = (
        f"AND NOT ({folded} LIKE '%#kept' AND substr({folded}, 6) ~ '{WRITER_IDENTITY_PATTERN}')"
    )
    assert ch_guard in steps_labels.LABEL_SET_USER
    assert pg_guard in steps_pg._LABEL_SET_OF_USER
    assert pg_guard in steps_pg._LABEL_SET_OF_SPELLINGS
