"""`bots.list`'s `answers_unmapped`: whether the rows of a bot's `assistant.ask` answers
(the op or the chat route) over the last 30 days, in the namespaces of its own roles that
the reader's view reaches, are filed under a person it could not match to a Loom account
(`user_id` `unmapped:<id>`), for every reader, a platform admin included. One statement an
org over both streams of the ledger, each on a prefix of its key, with a LIMIT; null when
it cannot be read and for a bot with a role on `*`."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.auth import machines
from server.auth.jwt import mint_token
from server.identity.store import bot_activity
from server.operations.base import Role
from tests.unit.ch_fake import RecordingCH, Statement
from tests.unit.grant_maps import install_grant_map
from tests.unit.test_bot_listing_registered_roles import _listing, _platform_admin, _row
from tests.unit.test_bot_listing_registered_roles import registry as registry  # the fixture

# (org, namespace, subject): the `assistant.ask` rows of the window filed under an unmapped
# person, in the ordinary stream and, for a marked answer, in the private one.
_ROWS: list[tuple[str, str, str]] = []
_MARKED: list[tuple[str, str, str]] = []
_STREAMS = {"loom.agent_events": _ROWS, "loom.agent_events_private": _MARKED}


def _answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """The statement's WHERE over the rows of each stream it reads, from the parameters it
    binds."""
    names = {n for k, v in params.items() if k.startswith("namespaces") for n in v}
    subjects = {s for k, v in params.items() if k.startswith("subjects") for s in v}
    hits = {
        (subject, ns)
        for table, rows in _STREAMS.items()
        if f"FROM {table}\n" in sql
        for org, ns, subject in rows
        if org == params["org"] and ns in names and subject in subjects
    }
    return [{"subject": s, "namespace": ns} for s, ns in sorted(hits)][: params["n"]]


@pytest.fixture
def ledger(registry: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[RecordingCH]:
    install_grant_map(monkeypatch, registry["grants"])
    ch = RecordingCH().on("loom.agent_events", _answer)
    monkeypatch.setattr(bot_activity, "_default_client", lambda: ch)
    _ROWS.clear()
    _MARKED.clear()
    yield ch
    _ROWS.clear()
    _MARKED.clear()


def _labels(answer: Any) -> dict[str, Any]:
    assert answer.status_code == 200, answer.text
    return {b["name"]: b["answers_unmapped"] for b in answer.json()["bots"]}


def _org_admin() -> str:
    return mint_token(subject="lee", org="acme", namespaces=["*"], roles=["org_admin"])


def _read(ch: RecordingCH, org: str) -> Statement:
    (statement,) = [c for c in ch.calls if c.params["org"] == org]
    return statement


def _names(statement: Statement, prefix: str) -> list[str]:
    return sorted(v for k, vs in statement.params.items() if k.startswith(prefix) for v in vs)


def test_a_bot_with_a_recent_row_is_labelled_and_another_is_not(ledger: RecordingCH) -> None:
    """Fails when a bot is labelled for another bot's row or for another org's, or when
    the read is not one bounded statement an org on the ledger key's prefix."""
    _ROWS.extend([("acme", "triage", "sa:acme-ci"), ("globex", "triage", "sa:acme-ci")])
    assert _labels(_listing(_platform_admin())) == {
        "acme-ci": True,
        "globex-ci": False,
        "globex-old": False,
    }
    (acme,) = ledger.calls
    assert acme.params["org"] == "acme"
    assert _names(acme, "subjects") == ["sa:acme-ci"]
    assert _names(acme, "namespaces") == ["triage"]
    assert acme.params["n"] == 1 and "LIMIT {n:UInt32}" in acme.sql
    # Each stream's branch keeps to the key's prefix and to the rows filed under a person.
    for term in ("agent = '-'", "operation = 'assistant.ask'", "startsWith(user_id, "):
        assert acme.sql.count(term) == 2, term
    assert acme.params["unmapped"] == "unmapped:"
    assert acme.params["days"] == bot_activity.WINDOW_DAYS == 30
    # globex's bots hold roles only on `crypt`, which the reader's view leaves out: no
    # namespace to read, so no statement, and neither bot answered anyone there.


def test_each_org_is_read_on_its_own_rows(
    ledger: RecordingCH, registry: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when one org's rows label another org's bot of the same name."""

    async def listed() -> list[dict[str, Any]]:
        return [
            _row("ci", "acme", [("triage", "writer")]),
            _row("ci", "globex", [("triage", "writer")]),
        ]

    monkeypatch.setattr(machines, "listed", listed)
    _ROWS.append(("globex", "triage", "sa:ci"))
    listed_bots = _listing(_platform_admin()).json()["bots"]
    assert {(b["org"], b["answers_unmapped"]) for b in listed_bots} == {
        ("acme", False),
        ("globex", True),
    }
    assert sorted(c.params["org"] for c in ledger.calls) == ["acme", "globex"]


def test_an_unread_ledger_answers_null_and_still_lists_the_bots(
    ledger: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_a: Any, **_k: Any) -> Any:
        raise OSError("the ledger is down")

    monkeypatch.setattr(ledger, "query_all", down)
    # globex's bots are read in no namespace of the view, so nothing is left unread there.
    assert _labels(_listing(_platform_admin())) == {
        "acme-ci": None,
        "globex-ci": False,
        "globex-old": False,
    }


def test_a_bot_with_a_role_on_every_namespace_is_never_labelled(
    ledger: RecordingCH, registry: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a `*` bot is answered true or false: no read bounded by namespace covers
    its rows, so neither would be what it did."""

    async def listed() -> list[dict[str, Any]]:
        return [
            _row("acme-ci", "acme", [("triage", "writer")]),
            _row("acme-all", "acme", [("*", "viewer")]),
        ]

    monkeypatch.setattr(machines, "listed", listed)
    _ROWS.extend([("acme", "triage", "sa:acme-ci"), ("acme", "triage", "sa:acme-all")])
    assert _labels(_listing(_platform_admin())) == {"acme-ci": True, "acme-all": None}
    acme = _read(ledger, "acme")
    assert _names(acme, "subjects") == ["sa:acme-ci"]
    assert _names(acme, "namespaces") == ["triage"]


def test_a_bot_is_labelled_only_for_rows_in_the_namespaces_of_its_own_roles(
    ledger: RecordingCH, registry: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`acme-a` holds a role on `triage` alone and `acme-b` on `support` alone. `acme-a`'s
    row names an unmapped person in `support`, where it holds no role (a refused answer,
    or a role it held before). Fails when `acme-a` is labelled for it because the one
    statement reads both bots' namespaces."""

    async def listed() -> list[dict[str, Any]]:
        return [
            _row("acme-a", "acme", [("triage", "writer")]),
            _row("acme-b", "acme", [("support", "writer")]),
        ]

    monkeypatch.setattr(machines, "listed", listed)
    _ROWS.append(("acme", "support", "sa:acme-a"))
    assert _labels(_listing(_platform_admin())) == {"acme-a": False, "acme-b": False}
    acme = _read(ledger, "acme")
    assert _names(acme, "namespaces") == ["support", "triage"]
    assert acme.params["n"] == 4  # one row a (bot, namespace) pair: the LIMIT cuts nothing
    _ROWS.append(("acme", "support", "sa:acme-b"))
    assert _labels(_listing(_platform_admin())) == {"acme-a": False, "acme-b": True}


def test_a_marked_answer_labels_the_bot_from_the_private_stream(
    ledger: RecordingCH, registry: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An answer in a namespace with mirrored sources is marked, and its row, filed under
    the person, is kept in the private stream. Fails when the statement reads the ordinary
    stream alone, so `acme-ci` lists false for an answer it gave, whatever the namespace's
    sources are now."""

    async def listed() -> list[dict[str, Any]]:
        return [
            _row("acme-ci", "acme", [("triage", "writer")]),
            _row("acme-hr", "acme", [("handbook", "viewer")]),
        ]

    monkeypatch.setattr(machines, "listed", listed)
    _MARKED.append(("acme", "triage", "sa:acme-ci"))
    assert _labels(_listing(_platform_admin())) == {"acme-ci": True, "acme-hr": False}
    acme = _read(ledger, "acme")
    assert _names(acme, "namespaces") == ["handbook", "triage"]
    assert acme.params["n"] == 4  # each pair once, from either stream


def test_an_org_admin_is_not_shown_what_a_bot_did_in_a_restricted_namespace(
    ledger: RecordingCH, registry: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`acme-ci` holds roles on `triage` and on the restricted `vault`, and answered an
    unmapped person only in `vault`. Fails when an org admin without a grant on `vault`
    is told so, or reads `vault`'s rows: its page equals the one where the bot holds no
    role on `vault`."""
    _ROWS.append(("acme", "vault", "sa:acme-ci"))
    assert _labels(_listing(_org_admin())) == {"acme-ci": False}
    assert _names(_read(ledger, "acme"), "namespaces") == ["triage"]
    with_vault = _listing(_org_admin()).json()["bots"]

    async def listed() -> list[dict[str, Any]]:
        return [_row("acme-ci", "acme", [("triage", "writer")])]

    ledger.calls.clear()
    monkeypatch.setattr(machines, "listed", listed)
    without_vault = _listing(_org_admin()).json()["bots"]
    assert with_vault == without_vault
    assert _names(_read(ledger, "acme"), "namespaces") == ["triage"]


def test_a_platform_admin_is_shown_a_restricted_namespaces_rows_only_with_a_direct_grant(
    ledger: RecordingCH, registry: dict[str, Any]
) -> None:
    """Fails when a platform admin reads the rows of a restricted namespace it holds no
    live direct grant on, though it lists the bot's role there; or is not shown them once
    it holds one."""
    _ROWS.append(("acme", "vault", "sa:acme-ci"))
    answer = _listing(_platform_admin())
    assert _labels(answer)["acme-ci"] is False
    (acme_ci,) = [b for b in answer.json()["bots"] if b["name"] == "acme-ci"]
    assert acme_ci["namespace_roles"] == ["triage=writer", "vault=writer"]
    assert _names(_read(ledger, "acme"), "namespaces") == ["triage"]

    # The restricted gate's two factors: a token that names `vault`, and a live direct grant
    # there on its own subject. The member role a sign-in carries is the token's role there;
    # the platform role counts for none.
    naming = mint_token(
        subject="ops", org="acme", namespaces=["*", "vault"], roles=["writer", "platform_admin"]
    )
    ledger.calls.clear()
    assert _labels(_listing(naming))["acme-ci"] is False
    registry["grants"][("acme", "vault", "ops")] = Role.VIEWER
    ledger.calls.clear()
    assert _labels(_listing(naming))["acme-ci"] is True
    assert _names(_read(ledger, "acme"), "namespaces") == ["triage", "vault"]
