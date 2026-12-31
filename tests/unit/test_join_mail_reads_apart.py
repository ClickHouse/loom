"""The mail a `namespace.join` request, or a source's removal, sends its admins counts in no
part of the request: the admins' addresses are theirs and the mail limits' state is what
other requests left, so finding whom to mail, the attempts it records under the limits
included, is private work (`ch.uncounted_in_request`). The request counts the same
statements, rows and bytes, the same `ch` and `pg` parts of `Server-Timing`, the same
figures on its ledger row and the same budget shape whether its admins hold verified
login emails and how much mail the org, and each mailbox, took lately, or not. An
invitation's check of the limits reads them apart too (`Attempts.counts_apart`) and counts
the attempts it records, which are the caller's own. Each statement runs on
clickhouse-local over the production tables, and its rows read are clickhouse-local's own
progress; the Postgres authority's statements are noted as a store's client notes them."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from server.auth import attempts, pg_attempts
from server.core import ch, pg, request_work
from server.identity.app import admin_mail, invites, mail
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read, run

ORG = "o"
_TABLES = ("namespace_grants", "namespaces", "sso_links", "auth_attempts")
# The namespace's admins, the same in every world: the join's answer names them.
ADMINS = ["ann", "bob", "cat", "dan"]
_GRANTS = (
    "INSERT INTO loom.namespace_grants"
    " (org, namespace, subject, role, granted_at, granted_by, revoked_at, version, status)"
    " SELECT 'o', 'mine', arrayJoin(['ann', 'bob', 'cat', 'dan']), 'admin',"
    " '2026-01-01 00:00:01', 'op', NULL, 1, 'active'"
)


def _attempts(kind: str, key: str, n: int) -> str:
    """`n` attempts of `kind` under `key`, made a moment ago by other requests."""
    return (
        "INSERT INTO loom.auth_attempts (kind, key_sha256, at)"
        f" SELECT '{kind}', '{attempts._digest(key)}', now64(3) FROM numbers({n})"
    )


def _busy() -> tuple[str, ...]:
    """Three of the admins' accounts, each with a verified login email (no password), bob's
    mailbox past its limit, the org's mail of the hour, and other orgs' mail, merged."""
    return (
        "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email)"
        " SELECT 'o', concat('home-', s), s, concat(s, '@example.com')"
        " FROM (SELECT arrayJoin(['ann', 'bob', 'cat']) AS s)",
        _attempts("invite.mail.address", "bob@example.com", 3),
        _attempts("invite.mail.address", "pat@example.com", 2),
        _attempts("invite.mail.org", ORG, 60),
        *(_attempts("invite.mail.address", f"x{i}@other.example", 2) for i in range(40)),
        *(_attempts("invite.mail.org", f"p{i}", 5) for i in range(40)),
        "OPTIMIZE TABLE loom.auth_attempts FINAL",
    )


@pytest.fixture(scope="module")
def worlds(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Two stores with the same admin grants that differ in the admins' accounts and in the
    mail other requests sent. The cases run real SQL, so they skip without the `clickhouse`
    binary."""
    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    made = {"quiet": (_GRANTS,), "busy": (_GRANTS, *_busy())}
    out = {}
    for name, rows in made.items():
        path = tmp_path_factory.mktemp(name)
        run([*(ddl(t) for t in _TABLES), *rows], "SELECT 1", path=path)
        out[name] = path
    return out


class _Measured:
    """A client over a world: each statement's rows read noted on the bound work, as the
    client notes a statement's summary (64 bytes a row), and the `log_comment` it would
    send. An insert is noted as a statement that reads nothing and kept here: every case
    shares the world. The count of the limits answers its time as the driver types it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.comments: list[str] = []
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], *_: Any, **__: Any) -> None:
        request_work.note_ch_summary({"read_rows": 0, "read_bytes": 0, "elapsed_ns": 1_000_000})
        self.comments.append(str(ch.query_settings().get("log_comment", "")))
        self.inserted.append((table, rows))

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        rows, read = rows_read(sql, params, path=self.path)
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 64 * read, "elapsed_ns": 1_000_000}
        )
        self.comments.append(str(ch.query_settings().get("log_comment", "")))
        for r in rows:
            if isinstance(r.get("now"), str):
                r["now"] = datetime.fromisoformat(r["now"]).replace(tzinfo=UTC)
        return rows

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


class _Counted(NamedTuple):
    """What one call answered and left on the request it ran in."""

    answer: Any
    # The counted statements, rows read and bytes read.
    work: tuple[int, int, int]
    timing: str  # the `Server-Timing` the request would send
    ledger: dict[str, str]  # the request's figures on its ledger row
    shape: str  # the budget shape the request noted
    comments: list[str]  # each statement's `log_comment`
    inserted: list[str]  # the table of each row inserted


@pytest.fixture(autouse=True)
def _mail(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """A server that sends mail, each send noted by its address, and a caller to count the
    limits against. No limit this process saw past its room outlives a case."""
    sent: list[str] = []

    async def send(to: str, **_: Any) -> bool:
        sent.append(to)
        return True

    monkeypatch.setattr(mail, "can_send", lambda: True)
    monkeypatch.setattr(mail, "link_base", lambda: "https://loom.example")
    monkeypatch.setattr(mail, "send_request", send)
    monkeypatch.setattr(mail, "send_privacy_removal", send)
    monkeypatch.setattr(invites, "mail_maker", lambda org: "joiner")
    attempts._known_over.clear()
    yield sent
    attempts._known_over.clear()


async def _counted(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    call: Callable[[], Awaitable[Any]],
    sent: list[str],
    tag: str,
) -> _Counted:
    """One `call` in its own HTTP request under `tag`; the answer is what it answered and
    the addresses it mailed."""
    attempts._known_over.clear()
    sent.clear()
    note_budget_shape("")
    client = _Measured(path)
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(tag):
        answer = await call()
        timing = server_timing_header(5, narrowed=False)
        shape = current_budget_shape()
    work = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes)
    return _Counted(
        (answer, sorted(sent)),
        work,
        timing,
        request_work_columns(bag),
        shape,
        client.comments,
        [table for table, _ in client.inserted],
    )


async def _apart(
    monkeypatch: pytest.MonkeyPatch,
    worlds: dict[str, Path],
    call: Callable[[], Awaitable[Any]],
    sent: list[str],
    tag: str,
) -> tuple[_Counted, _Counted]:
    """`call` in both worlds; fails when the request's figures differ."""
    quiet = await _counted(monkeypatch, worlds["quiet"], call, sent, tag)
    busy = await _counted(monkeypatch, worlds["busy"], call, sent, tag)
    assert (busy.work, busy.timing, busy.ledger, busy.shape) == (
        quiet.work,
        quiet.timing,
        quiet.ledger,
        quiet.shape,
    )
    return quiet, busy


async def _join_mail() -> None:
    """What a join that filed a request runs once its claim is released."""
    await invites.tell_admins(
        ORG,
        "mine",
        kind="memory",
        requester="joiner",
        role="writer",
        admins=ADMINS,
        restricted=False,
    )


async def test_a_join_counts_none_of_its_admins_mail(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch, _mail: list[str]
) -> None:
    """Fails when the join counts the reads of its admins' mail limits, or the attempts it
    records under them: which admins hold a verified login email, which mailbox is past its
    limit and how much mail the org took lately would show in the join's statements, rows
    and bytes, and whether any admin holds an address in its budget shape. The limits still
    hold: bob's mailbox is past its limit, so ann and cat are mailed and bob is not."""
    quiet, busy = await _apart(monkeypatch, worlds, _join_mail, _mail, "namespace.join req-1")
    assert quiet.answer == (None, [])
    assert busy.answer == (None, ["ann@example.com", "cat@example.com"])
    assert busy.work == (0, 0, 0)
    assert busy.shape == "mail"
    # Each limit's attempt for ann and cat was recorded, apart from the request.
    assert busy.inserted.count(attempts.TABLE) == 6
    assert busy.comments and set(busy.comments) == {"namespace.join"}


async def _removal_mail() -> None:
    await admin_mail.tell_source_admins(ORG, "mine", source="drive", documents=2, reason="privacy")


async def test_a_source_removal_counts_its_admins_grants_and_none_of_their_mail(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch, _mail: list[str]
) -> None:
    """Fails when a source's removal counts its admins' addresses or mail limits. The
    namespace's admin grants, which the removal's admin caller reads, stay counted, and the
    removal keeps its own budget shape."""
    note = "knowledge.source.set_rules req-1"
    quiet, busy = await _apart(monkeypatch, worlds, _removal_mail, _mail, note)
    assert busy.answer == (None, ["ann@example.com", "cat@example.com"])
    assert busy.work[0] == 1  # the namespace's admins
    assert busy.shape == ""
    assert busy.comments.count(note) == 1


async def _invited() -> bool:
    return await invites._may_mail(ORG, "inviter", "pat@example.com")


async def test_an_invitation_counts_its_attempts_and_none_of_the_limits_reads(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch, _mail: list[str]
) -> None:
    """Fails when an invitation's check of the mail limits counts their reads: the attempts
    other orgs made at the invited mailbox, and other principals' at the org, would show in
    its rows and bytes. The attempts it records, under the sender, the org and the mailbox,
    are its own and stay counted under its tag."""
    tag = "grants.invite req-1"
    quiet, busy = await _apart(monkeypatch, worlds, _invited, _mail, tag)
    assert quiet.answer == busy.answer == (True, [])
    assert busy.work == (3, 0, 0)
    assert busy.comments.count(tag) == 3
    assert set(busy.comments) == {tag, "grants.invite"}


async def test_under_postgres_a_limit_counts_its_attempts_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, under the Postgres authority, a mail limit's counts or its take of new-key
    admissions count on the request: each reads what other requests left. The attempts it
    records are counted."""
    counted: list[str] = []

    def noted(what: str, answer: Any) -> Callable[..., Awaitable[Any]]:
        async def statement(*_: Any, **__: Any) -> Any:
            request_work.note_pg_statement(1.0)
            if request_work.current() is bag:
                counted.append(what)
            return answer

        return statement

    bag = request_work.RequestWork()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_attempts, "counts", noted("counts", {}))
    monkeypatch.setattr(pg_attempts, "take", noted("take", (64, 300.0)))
    monkeypatch.setattr(pg_attempts, "insert", noted("insert", datetime.now(UTC)))
    monkeypatch.setattr(attempts, "_blocks", {})
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag("grants.invite"):
        assert await _invited()
    assert counted == ["insert"] * 3
    assert bag.pg_statements == 3
