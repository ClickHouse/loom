"""A namespace admin's export of a person (`erasure.export`, scope `speaker`) resolves the
person's Loom user ids (`person_export.loom_users`), by which its read receipts name the
person (`person_export.receipt_people`) and which its cursors carry, as an administrator of
the exported namespaces can tell: an account of the org whose login handle or verified
contact email an email is, or a grant or a request row of those namespaces written under
it. A grant or a request row of a namespace the caller does not administer makes no Loom
user of the person, and the request counts the same statements, rows and bytes, and so the
same `ch` part of `Server-Timing`, whether other namespaces hold ledger rows and grants and
other principals hold accounts, or not: the grant and ledger reads are bound to the
exported namespaces by each table's `(org, namespace)` key prefix, and the account
registry's reads run as private work. Rows inserted apart lie in parts of their own, which
the key skips whole. Once a merge puts another namespace's rows in the same part, the
granule at each end of the exported namespaces' key range can also hold rows of the
namespace next to it, and the read counts those rows; the answer stays the same. An
org-wide export asks of the whole org. Each statement runs on clickhouse-local over the
production tables, and its rows read are clickhouse-local's own progress."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from server.auth import aliases
from server.core import ch, request_work
from server.erasure.app import person_export as pe
from server.erasure.domain.scopes import parse_speaker_scope
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG = "acme"
TAG, OP = "erasure.export req-1", "erasure.export"
PREVIEW = "6f1c0f8e-2b4a-4c1e-9a57-0d3e5b7c9a10"
# The person's address: a verified alias of her account `ana`, so neither its handle nor
# its contact email.
EMAIL = "ana@mail.example.com"
_TABLES = (
    "namespaces",
    "sso_links",
    "person_aliases",
    "namespace_grants",
    "agent_events",
    "agent_events_private",
)
# The person's account, whose contact email her sign-in verified, and her alias.
_PERSON = (
    "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email)"
    " VALUES ('acme', 'home-ana', 'ana', 'ana@example.com')",
    "INSERT INTO loom.person_aliases (org, person, address, origin, state, entered_by, version)"
    f" VALUES ('acme', 'ana', '{EMAIL}', 'user', 'verified', 'ana', 1)",
)
_EVENTS = (
    "INSERT INTO loom.agent_events (org, namespace, agent, operation, subject,"
    " impersonated_by, kind)"
)
# `sales`'s ledger, the same in every world: another subject's request.
_SALES_LEDGER = (
    f"{_EVENTS} VALUES ('acme', 'sales', '-', 'memory.search', 'bo@example.com', '', 'request')"
)
# The person's own request in `sales`, made with a token under her address.
_SALES_REQUEST = (
    f"{_EVENTS} VALUES ('acme', 'sales', '-', 'memory.search', '{EMAIL}', '', 'request')"
)
# `hr`, which the caller does not administer: the person's request and grant there, and
# other principals' requests.
_HR = (
    f"{_EVENTS} VALUES ('acme', 'hr', '-', 'memory.search', '{EMAIL}', '', 'request')",
    f"{_EVENTS} SELECT 'acme', 'hr', '-', 'memory.search',"
    " concat('member', toString(number), '@example.com'), '', 'request' FROM numbers(500)",
    "INSERT INTO loom.namespace_grants (org, namespace, subject, role, granted_by, version)"
    f" VALUES ('acme', 'hr', '{EMAIL}', 'viewer', 'op', 1)",
)
# Other principals' accounts, each with a verified email.
_OTHER_ACCOUNTS = (
    "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email)"
    " SELECT 'acme', concat('home-member', toString(number)), concat('member', toString(number)),"
    " concat('member', toString(number), '@example.com') FROM numbers(300)"
)
# Merges each world's ledger into one part a partition, as a background merge does.
_MERGED = "OPTIMIZE TABLE loom.agent_events FINAL"
# `loom.agent_events`'s index granularity: the rows of one granule at most.
_GRANULE = 8192
# What the person's receipts name her by when she is no Loom user, and the spellings of her
# Loom user id `ana` when she is one.
_UNMAPPED = [EMAIL, f"unmapped:{EMAIL}"]
_ANA = ["ana", "ana@example.com"]


def _world(path: Path, *rows: str) -> Path:
    run([*(ddl(t) for t in _TABLES), *rows], "SELECT 1", path=path)
    return path


@pytest.fixture(scope="module")
def worlds(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Orgs' stores that differ only in another namespace's rows and other principals'
    accounts, with the person's request in `sales` or not, and with the ledger's parts
    merged or not."""
    made = {
        "alone": (*_PERSON, _SALES_LEDGER),
        "crowded": (*_PERSON, _SALES_LEDGER, *_HR, _OTHER_ACCOUNTS),
        "in sales": (*_PERSON, _SALES_LEDGER, _SALES_REQUEST),
        "in sales, crowded": (*_PERSON, _SALES_LEDGER, _SALES_REQUEST, *_HR, _OTHER_ACCOUNTS),
        "alone, merged": (*_PERSON, _SALES_LEDGER, _MERGED),
        "crowded, merged": (*_PERSON, _SALES_LEDGER, *_HR, _OTHER_ACCOUNTS, _MERGED),
    }
    return {
        name: _world(tmp_path_factory.mktemp(name.replace(", ", "-").replace(" ", "-")), *rows)
        for name, rows in made.items()
    }


class _Measured:
    """A client over a world: each statement's rows read noted on the bound work, as the
    client notes a statement's summary (64 bytes a row)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.statements: list[str] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        rows, read = rows_read(sql, params, path=self.path)
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 64 * read, "elapsed_ns": 1_000_000}
        )
        self.statements.append(sql)
        return rows

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


class _Counted(NamedTuple):
    """What one export's resolution answered and left on its request."""

    answer: Any
    # The counted statements, rows read and bytes read.
    work: tuple[int, int, int]
    timing: str  # the `Server-Timing` the request would send
    statements: list[str]  # each statement's text, counted or not


async def _counted(
    monkeypatch: pytest.MonkeyPatch, path: Path, read: Callable[[], Awaitable[Any]]
) -> _Counted:
    """`read` in its own HTTP request under `TAG`, with nothing of the org cached."""
    aliases.invalidate_org(ORG)
    client = _Measured(path)
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        answer = await read()
        timing = server_timing_header(5, narrowed=False)
    work = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes)
    return _Counted(answer, work, timing, client.statements)


def _person(*, org_wide: bool, emails: tuple[str, ...] = (EMAIL,)) -> pe.Person:
    """The person exported from `sales`, by a namespace admin of it or org-wide."""
    scope = {
        "preview_id": PREVIEW,
        "namespaces": ["sales"],
        "identifiers": {"emails": list(emails)},
    }
    return pe.Person(
        org=ORG,
        scope=parse_speaker_scope(json.dumps(scope)),
        namespaces=("sales",),
        unchecked=(),
        view="org_admin" if org_wide else "namespace_admin",
        org_wide=org_wide,
        forms={},
    )


def _export(p: pe.Person) -> Callable[[], Awaitable[tuple[tuple[str, ...], list[str]]]]:
    """What the first page resolves of the person: her Loom user ids, which its cursors
    carry, and the values its read receipts name her by."""

    async def read() -> tuple[tuple[str, ...], list[str]]:
        users = await pe.loom_users(p)
        return users, await pe.receipt_people(replace(p, loom_users=users))

    return read


@pytest.mark.parametrize("merged", [False, True], ids=["parts apart", "merged"])
async def test_another_namespaces_rows_make_no_loom_user_of_the_person_for_a_namespace_admin(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    """Fails when a namespace admin's export asks whether the person is a Loom user of the
    whole org: her request and grant in `hr`, which the caller does not administer, would
    make her one, so the receipts it serves would name her by her account's spellings too
    and its cursors carry her user id, and the read of the org's whole ledger would tell
    the caller, through the request's rows and bytes and the `ch` part of
    `Server-Timing`, how many rows other namespaces hold. Once the ledger's parts are
    merged, the granule that holds the start of `sales`'s key range holds `hr`'s rows too:
    the answer is the same, and the rows counted differ by no more than a granule at each
    end of that range."""
    p = _person(org_wide=False)
    suffix = ", merged" if merged else ""
    alone = await _counted(monkeypatch, worlds["alone" + suffix], _export(p))
    crowded = await _counted(monkeypatch, worlds["crowded" + suffix], _export(p))
    assert alone.answer == crowded.answer == ((), sorted(_UNMAPPED))
    assert crowded.work[0] == alone.work[0] == 1  # the grants and requests of `sales`
    if merged:
        assert 0 <= crowded.work[1] - alone.work[1] <= 2 * _GRANULE
        return
    assert (crowded.work, crowded.timing) == (alone.work, alone.timing)
    # No statement reads another namespace's ledger rows or grants.
    ledger = [sql for sql in crowded.statements if "agent_events" in sql]
    assert ledger and all("namespace IN {ns:Array(String)}" in sql for sql in ledger)


@pytest.mark.parametrize(
    ("emails", "world"),
    [((EMAIL,), "in sales"), (("ana@example.com",), "alone")],
    ids=["request in the namespace", "account"],
)
async def test_a_namespace_admin_finds_the_loom_user_its_namespace_or_the_registry_names(
    worlds: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    emails: tuple[str, ...],
    world: str,
) -> None:
    """Fails when a namespace admin's export misses a Loom user its own namespace's request
    row, or the account registry, names, or when the account registry's reads count on the
    request: each takes in every account of the org, so the request's rows and bytes would
    follow how many accounts other principals hold."""
    p = _person(org_wide=False, emails=emails)
    alone = await _counted(monkeypatch, worlds[world], _export(p))
    crowded_world = "in sales, crowded" if world == "in sales" else "crowded"
    crowded = await _counted(monkeypatch, worlds[crowded_world], _export(p))
    expected = sorted({*_ANA, *(e.lower() for e in emails), *(f"unmapped:{e}" for e in emails)})
    assert alone.answer == crowded.answer == (("ana",), expected)
    assert (crowded.work, crowded.timing) == (alone.work, alone.timing)


async def test_an_org_wide_export_asks_of_the_whole_org(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An org admin reads every namespace: the person's request or grant in `hr` makes
    her a Loom user, read on the request."""
    p = _person(org_wide=True)
    alone = await _counted(monkeypatch, worlds["alone"], _export(p))
    crowded = await _counted(monkeypatch, worlds["crowded"], _export(p))
    assert alone.answer == ((), sorted(_UNMAPPED))
    assert crowded.answer == (("ana",), sorted({*_ANA, *_UNMAPPED}))
    ledger = [sql for sql in crowded.statements if "agent_events" in sql]
    assert ledger and not [sql for sql in ledger if "{ns:Array(String)}" in sql]
