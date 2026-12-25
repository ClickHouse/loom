"""Who reads a row kept for a writer with no person (`label_scope.entry_admitted` and the
statement `_admitted_sql` renders): the kept entry of a writer identity,
`user:<identity>#kept`, is held by a request of that writer identity alone, under any
audience, and never by a person who reads as it."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import AdmitContext, LabelScope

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


def test_the_row_needs_its_namespaces_too() -> None:
    ctx = AdmitContext(frozenset(), writer="tok:jti-1")
    assert not label_scope.set_admitted(["r1#0", TOKEN], ctx)
    assert label_scope.set_admitted([TOKEN], ctx)
