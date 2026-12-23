"""Two orgs, each with an account named `ida`: revoking the subject in one org refuses that
org's tokens, the tokens made from them there and its sign-in, and leaves the other org's
account working, in either storage mode, whatever the org's name. The callers pass `fresh`,
which makes this process another one that has read no revocation yet."""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth import jwt, revocation, subject_revocation
from tests.integration._resources import unique_org

Fresh = Callable[[], Awaitable[None]]


def _token(subject: str, org: str, *, issued_at: int, creator: str | None = None) -> str:
    return jwt.mint_token(subject, org, ["docs"], ["writer"], issued_at=issued_at, creator=creator)


def _refused(token: str) -> bool:
    try:
        jwt.verify_token(token)
    except jwt.TokenError as e:
        assert "revoked" in str(e), e
        return True
    return False


async def _signs_in(subject: str, org: str) -> bool:
    """Whether a sign-in of `subject` to `org` now gets tokens, read from the store as the
    dashboard sign-in reads it (`oauth._dashboard_signed_in`)."""
    return not await revocation.subjects_revoked([subject], issued_at=int(time.time()), org=org)


async def two_orgs_with_ida(fresh: Fresh) -> tuple[str, str, str]:
    """The outright revocation of `ida` in initech: the org names, and ida's subject."""
    initech, acme = unique_org("initech"), unique_org("acme")
    ida = f"ida-{uuid.uuid4().hex[:8]}"
    done = await subject_revocation.revoke_subject(ida, by="admin:test", org=initech)
    assert done.outright and done.row["issued_before"] is None
    await fresh()
    await revocation.refresh()
    now = int(time.time())
    assert _refused(_token(ida, initech, issued_at=now))
    assert not _refused(_token(ida, acme, issued_at=now))
    assert not await _signs_in(ida, initech)
    assert await _signs_in(ida, acme)
    # A token ida made in initech is refused with it; one made in acme works.
    laptop = f"sa:laptop-{uuid.uuid4().hex[:6]}"
    assert _refused(_token(laptop, initech, issued_at=now, creator=ida))
    assert not _refused(_token(laptop, acme, issued_at=now, creator=ida))
    # A token of no one org acts in initech too.
    assert _refused(_token(ida, "*", issued_at=now))
    listed = await revocation.list_active(subject=ida)
    assert [(r["kind"], r.get("org"), r["jti"]) for r in listed] == [("revocation", initech, ida)]
    return initech, acme, ida


async def a_cutoff_in_one_org(fresh: Fresh) -> None:
    """A cutoff in initech refuses initech's tokens issued before it alone."""
    initech, acme = unique_org("initech"), unique_org("acme")
    bo = f"bo-{uuid.uuid4().hex[:8]}"
    at = subject_revocation.cutoff(datetime.now(UTC) - timedelta(minutes=10))
    done = await subject_revocation.revoke_subject(bo, by="admin:test", org=initech, at=at)
    assert not done.outright
    await fresh()
    await revocation.refresh()
    before = int((at - timedelta(minutes=5)).timestamp())
    after = int(time.time())  # a token issued after the cutoff, and not ahead of the clock
    assert _refused(_token(bo, initech, issued_at=before))
    assert not _refused(_token(bo, initech, issued_at=after))
    assert not _refused(_token(bo, acme, issued_at=before))
    assert await revocation.cutoffs([bo], org=initech) == {bo: int(at.timestamp())}
    assert await revocation.cutoffs([bo], org=acme) == {}
    listed = await revocation.list_active(subject=bo)
    assert [(r["kind"], r.get("org")) for r in listed] == [("cutoff", initech)]


async def an_org_named_before_the_label_rule(fresh: Fresh) -> str:
    """An org name from before the DNS-label rule, here with a space, a capital, `/` and
    `%`, gets a revocation of its own: `in_org_key` encodes its `%` and `/`, and every
    reader, the listing's statement included, names the org as it is spelt. Returns it."""
    legacy, acme = f"Initech Corp/{uuid.uuid4().hex[:6]}%", unique_org("acme")
    ed = f"ed-{uuid.uuid4().hex[:8]}"
    await subject_revocation.revoke_subject(ed, by="admin:test", org=legacy)
    await fresh()
    await revocation.refresh()
    now = int(time.time())
    assert _refused(_token(ed, legacy, issued_at=now))
    assert not _refused(_token(ed, acme, issued_at=now))
    assert not await _signs_in(ed, legacy)
    assert await _signs_in(ed, acme)
    listed = await revocation.list_active(subject=ed, orgs=[legacy])
    assert [(r["kind"], r.get("org"), r["jti"]) for r in listed] == [("revocation", legacy, ed)]
    assert await revocation.list_active(subject=ed, orgs=[acme]) == []
    assert await revocation.named_orgs(subject=ed) == [legacy]
    return legacy


async def an_org_spelt_with_other_capitals(fresh: Fresh, ch: Any) -> None:
    """Org names are case-sensitive: an org named with capitals before the DNS-label rule
    and a label org of the same letters each keep their own revocations, in the token check,
    the case-folded check of a subject and the export's read (`ch` its client)."""
    from server.cli import instance_export

    acme = unique_org("acme")
    legacy = acme.upper()
    ed = f"ed-{uuid.uuid4().hex[:8]}"
    await subject_revocation.revoke_subject(ed, by="admin:test", org=legacy, reason="left")
    await fresh()
    await revocation.refresh()
    now = int(time.time())
    assert _refused(_token(ed, legacy, issued_at=now))
    assert not _refused(_token(ed, acme, issued_at=now))
    assert not await _signs_in(ed, legacy)
    assert await _signs_in(ed, acme)
    assert revocation.revoked_outright_any_case(ed.upper(), legacy)
    assert not revocation.revoked_outright_any_case(ed, acme)
    named = [(legacy, ed), (acme, ed)]
    assert await instance_export.org_revoked(ch, named) == {(legacy, ed): "left"}


async def a_row_from_before_the_upgrade(fresh: Fresh) -> None:
    """A subject's row written before revocations named their org (its bare key, as the
    previous build writes it) still refuses the subject's tokens in every org."""
    initech, acme = unique_org("initech"), unique_org("acme")
    cy = f"cy-{uuid.uuid4().hex[:8]}"
    await revocation.revoke(cy, reason="left", revoked_by="cli:test")
    await fresh()
    await revocation.refresh()
    now = int(time.time())
    for org in (initech, acme, "*"):
        assert _refused(_token(cy, org, issued_at=now)), org
        assert not await _signs_in(cy, org), org
    listed = await revocation.list_active(subject=cy)
    assert [(r["kind"], r.get("org")) for r in listed] == [("revocation", None)]


def forget(monkeypatch: pytest.MonkeyPatch) -> Fresh:
    """`fresh` for a test: this process's revocation snapshot emptied. The subjects hold no
    connected account, so stopping theirs does nothing (the server binds the stopper at its
    start)."""
    from server.auth import account_lifecycle

    async def no_connections(subjects: list[str], **_: Any) -> None:
        return None

    monkeypatch.setattr(account_lifecycle, "_stopper", no_connections)

    async def fresh() -> None:
        for name, empty in (
            ("_revoked_jtis", frozenset()),
            ("_revoked_folded", frozenset()),
            ("_revoked_before", {}),
            ("_cut_off", {}),
            ("_in_orgs", {}),
            ("_recent", []),
            ("_pg", revocation._Snapshot()),
            ("_loaded", False),
        ):
            monkeypatch.setattr(revocation, name, empty)

    return fresh
