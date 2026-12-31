"""The consent listing and its last uses on clickhouse-local against the real tables: the
newest version of each consent decides, revoked and expired ones are not listed, the
caller's view is cut in the statement, so a consent it reaches none of is never read, and
the last use is the newest token issued under each consent within 30 days."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from server.auth import consent
from server.auth.org_view import OrgWideView
from server.core import ch
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _row(
    cid: str,
    *,
    bot: str = "helpdesk",
    person: str = "ada",
    namespaces: tuple[str, ...] = ("support",),
    expires_in: str = "INTERVAL 30 DAY",
    revoked: int = 0,
    version: int = 1,
) -> str:
    roles = ", ".join(f"('{n}', 'viewer')" for n in namespaces)
    return (
        "INSERT INTO loom.delegation_consents (org, bot_id, person_id, consent_id, ns_roles,"
        " granted_at, expires_at, revoked, version) VALUES"
        f" ('acme', '{bot}', '{person}', '{cid}', [{roles}], now64(3),"
        f" now64(3) + {expires_in}, {revoked}, {version})"
    )


SETUP = (
    ddl("delegation_consents"),
    _row("c1"),
    _row("c2", bot="notes", namespaces=("secret", "support")),
    _row("c3", person="bob"),
    _row("c4", bot="notes", revoked=0, version=1),
    _row("c4", bot="notes", revoked=1, version=2),  # its tombstone is the newest version
    _row("c5", expires_in="INTERVAL -1 DAY"),
    _row("c6", bot="vault", namespaces=("secret",)),
    _row("c7", bot="wiki", namespaces=("col-handbook",)),
    _row("c8", bot="wiki", namespaces=("col-other",)),
    # Another org's consent of the same bot and person.
    "INSERT INTO loom.delegation_consents (org, bot_id, person_id, consent_id, ns_roles,"
    " granted_at, expires_at, version) VALUES"
    " ('other', 'helpdesk', 'ada', 'c9', [('support', 'viewer')], now64(3),"
    " now64(3) + INTERVAL 30 DAY, 1)",
)


@pytest.fixture
def local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    db = KeptCH(tmp_path, *SETUP)
    monkeypatch.setattr(ch, "get_client", lambda: db)
    return db


async def _ids(**kw: object) -> list[str]:
    args: dict[str, object] = {"persons": None, "view": None, "limit": 50, **kw}
    consents, _ = await consent.listing("acme", **args)  # type: ignore[arg-type]
    return [c.consent_id for c in consents]


async def test_the_live_consents_of_the_persons_spellings_in_key_order(local: KeptCH) -> None:
    assert await _ids(persons=["ada", "user:ada"]) == ["c1", "c2", "c6", "c7", "c8"]
    [c1] = (await consent.listing("acme", persons=["ada"], bot="helpdesk", view=None, limit=5))[0]
    assert c1.expires_at > datetime.now(UTC) + timedelta(days=29) and c1.namespaces == ("support",)
    assert await _ids(persons=["bob"]) == ["c3"]
    assert await _ids(persons=[]) == []
    assert await _ids(bot="notes") == ["c2"]


async def test_the_view_is_cut_in_the_statement(local: KeptCH) -> None:
    every_collection = frozenset({"col-handbook", "col-other"})
    hidden = OrgWideView(hidden=frozenset({"secret"}), readable=every_collection)
    # c6 names only a hidden namespace; c2 still names one the caller sees.
    assert sorted(await _ids(view=hidden)) == ["c1", "c2", "c3", "c7", "c8"]
    collections = OrgWideView(hidden=frozenset(), readable=frozenset({"col-handbook"}))
    assert sorted(await _ids(view=collections)) == ["c1", "c2", "c3", "c6", "c7"]


async def test_a_page_ends_at_its_limit_and_the_next_starts_after_its_last_key(
    local: KeptCH,
) -> None:
    first, more = await consent.listing("acme", persons=None, view=None, limit=2)
    assert [c.consent_id for c in first] == ["c1", "c3"] and more
    last = first[-1]
    rest, more = await consent.listing(
        "acme", persons=None, view=None, limit=50, after=(last.bot, last.person, last.consent_id)
    )
    assert [c.consent_id for c in rest] == ["c2", "c6", "c7", "c8"] and not more


async def test_the_last_use_is_the_newest_token_of_each_consent_within_30_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)

    def audit(cid: str, at: datetime, event: str = "auth.delegation_token") -> str:
        return (
            "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject,"
            f" request_id) VALUES ('{at:%Y-%m-%d %H:%M:%S}', '{event}', 'acme', '-',"
            f' \'sa:helpdesk\', \'{{"jti":"j","consent_id":"{cid}","ttl_s":300}}\', \'r\')'
        )

    db = KeptCH(
        tmp_path,
        ddl("audit_log"),
        audit("c1", now - timedelta(days=2)),
        audit("c1", now - timedelta(hours=1)),
        audit("c2", now - timedelta(days=40)),
        audit("c3", now - timedelta(hours=2), event="auth.delegation_granted"),
    )
    monkeypatch.setattr(ch, "get_client", lambda: db)
    used = await consent.last_used("acme", ["c1", "c2", "c3"])
    assert used == {"c1": (now - timedelta(hours=1)).replace(tzinfo=UTC)}
    assert await consent.last_used("acme", []) == {}


async def test_a_last_use_unread_within_its_bound_answers_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the read runs unbounded: it parses every token row of the org in 30
    days, so a large org's listing would run past its budget rather than answer
    `last_use_unread`."""
    sent: list[object] = []

    class Away:
        async def query_all(self, *a: object, **k: object) -> list[dict[str, object]]:
            sent.append(k.get("settings"))
            raise RuntimeError("TIMEOUT_EXCEEDED")

    monkeypatch.setattr(ch, "get_client", lambda: Away())
    assert await consent.last_used("acme", ["c1"]) is None
    assert sent == [{"max_execution_time": consent.LAST_USE_READ_S}]
