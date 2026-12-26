"""A grant's expiry and reason: the SQL that ends a grant at its expiry and its Python
fold, the grant map's earliest expiry, the claim it caps and the re-read past it, the
repository listing's grant read, `grants.create`'s checks and row, a decision on a request,
the rewrites that carry both columns or blank the reason, and the SDK's create."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pytest
from pydantic import ValidationError as ModelError

from server.auth import authz
from server.auth.jwt import AuthInfo
from server.core import grant_cache, pg
from server.core.errors import BackendUnavailableError, ValidationError
from server.core.grant_cache import GrantMap
from server.core.grant_sql import LIVE_GRANT, UNENDED_GRANT, refuse_undecided, unended
from server.identity.api.models_grants import GrantsApproveInput, GrantsCreateInput
from server.identity.app import grants as grants_mod
from server.identity.domain.grants import GrantState
from server.identity.store import grants as grants_repo
from server.observability import audit
from server.operations.base import Role
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run

ORG = "acme"
local_only = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _grant(
    subject: str, *, expires: str = "NULL", revoked: bool = False, status: str = "active"
) -> str:
    """A grant row on `ns-<subject>`; `expires` is a ClickHouse expression."""
    revoked_at = "now()" if revoked else "NULL"
    return (
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, status, granted_at,"
        " granted_by, revoked_at, expires_at, reason, version) VALUES"
        f" ('{ORG}', 'ns-{subject}', '{subject}', 'writer', '{status}', now(), 'ops',"
        f" {revoked_at}, {expires}, 'audit', 1)"
    )


ROWS = (
    _grant("lasting"),
    _grant("ended", expires="now() - 60"),
    _grant("ending", expires="now() + 3600"),
    _grant("revoked", expires="now() + 3600", revoked=True),
    _grant("asking", expires="now() + 3600", status="pending"),
)


@local_only
def test_a_grant_ends_at_its_expiry_in_clickhouse() -> None:
    def subjects(where: str) -> list[str]:
        sql = f"SELECT subject FROM loom.namespace_grants FINAL WHERE {where} ORDER BY subject"
        return [r["subject"] for r in run([ddl("namespace_grants"), *ROWS], sql)]

    assert subjects(UNENDED_GRANT) == ["asking", "ending", "lasting"]
    assert subjects(LIVE_GRANT) == ["ending", "lasting"]


def test_the_python_fold_ends_a_grant_as_the_sql_does() -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    rows: dict[str, dict[str, datetime | None]] = {
        "lasting": {"revoked_at": None, "expires_at": None},
        "ended": {"revoked_at": None, "expires_at": now - timedelta(minutes=1)},
        "ending": {"revoked_at": None, "expires_at": now + timedelta(hours=1)},
        "revoked": {"revoked_at": now, "expires_at": now + timedelta(hours=1)},
        # An aware time, as a Postgres head answers it.
        "aware": {"revoked_at": None, "expires_at": datetime.now(UTC) + timedelta(hours=1)},
    }
    assert sorted(s for s, r in rows.items() if unended(r)) == ["aware", "ending", "lasting"]


def test_a_grant_row_that_leaves_out_its_expiry_or_reason_is_refused() -> None:
    decided = {"org": ORG, "namespace": "ns", "subject": "bob", "expires_at": None, "reason": ""}
    refuse_undecided([decided])
    for left_out in ("expires_at", "reason"):
        row = {k: v for k, v in decided.items() if k != left_out}
        with pytest.raises(ValueError, match=left_out):
            refuse_undecided([decided, row])


async def test_the_store_refuses_an_undecided_row_before_it_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _NoWrites:
        async def insert(self, *_a: Any, **_k: Any) -> None:
            raise AssertionError("an undecided row was written")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    with pytest.raises(ValueError, match="expires_at, reason"):
        undecided = {"org": ORG, "namespace": "ns", "subject": "bob"}
        await grants_repo.insert_row(undecided, ch=_NoWrites())  # type: ignore[arg-type]


# -- the grant map ------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    grant_cache.clear()
    yield
    grant_cache.clear()


@local_only
@pytest.mark.claim_cap
async def test_the_grant_map_keeps_the_earliest_expiry_among_the_grants_it_counted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def kim(namespace: str, expires: str, *, status: str = "active") -> str:
        return _grant("kim", expires=expires, status=status).replace("'ns-kim'", f"'{namespace}'")

    client = KeptCH(
        tmp_path,
        ddl("namespaces"),
        ddl("sso_links"),
        ddl("person_aliases"),
        ddl("namespace_grants"),
        kim("lasting", "NULL"),
        kim("later", "now() + 7200"),
        kim("sooner", "now() + 3600"),
        kim("ended", "now() - 60"),
        # A request admits nothing, so its expiry ends nothing the map counted.
        kim("asking", "now() + 60", status="pending"),
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    got = await grant_cache._read(ORG, "kim")
    assert got.ranks == {"lasting": 2, "later": 2, "sooner": 2, "ended": 0, "asking": 0}
    assert got.expires_at is not None
    in_an_hour = datetime.now(UTC) + timedelta(hours=1)
    assert abs((got.expires_at - in_an_hour).total_seconds()) < 30
    assert not got.ended()
    # The claim on a namespace whose grant ended is capped at no access, not left as minted.
    token = AuthInfo(
        subject="kim",
        org=ORG,
        namespaces=("ended", "sooner"),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    assert await authz.claim_cap(token, ORG, "ended") == 0
    assert await authz.claim_cap(token, ORG, "sooner") == 2


@local_only
async def test_the_repository_listings_grant_read_leaves_out_an_ended_grant(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from server.code.app import repos

    client = KeptCH(tmp_path, ddl("namespace_grants"), *ROWS)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    subjects = ("lasting", "ended", "ending", "revoked", "asking")
    keys = [(ORG, f"ns-{s}") for s in subjects]
    found = await repos._keyed_grants(client, [(ORG, s) for s in subjects], keys)
    assert sorted((r["namespace"], r["status"]) for r in found) == [
        ("ns-asking", "pending"),
        ("ns-ending", "active"),
        ("ns-lasting", "active"),
    ]


class _Reads:
    """`grant_cache._read`, answering the maps queued, or failing once `fail` is set."""

    def __init__(self, *maps: GrantMap) -> None:
        self.maps = list(maps)
        self.count = 0
        self.fail = False
        self.meanwhile: Callable[[], None] = lambda: None

    async def __call__(self, org: str, subject: str) -> GrantMap:
        self.count += 1
        if self.fail:
            self.meanwhile()
            raise RuntimeError("the store is down")
        return self.maps.pop(0)


def _map(expires_at: datetime | None) -> GrantMap:
    return GrantMap(ranks={"team": 2}, spellings=frozenset({"kim"}), expires_at=expires_at)


async def test_a_map_past_an_expiry_it_counted_is_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ended = datetime.now(UTC) - timedelta(seconds=1)
    reads = _Reads(_map(None), _map(ended), GrantMap(ranks={}))
    monkeypatch.setattr(grant_cache, "_read", reads)
    assert (await grant_cache.grant_map(ORG, "kim")).rank("team") == 2
    assert (await grant_cache.grant_map(ORG, "kim")).rank("team") == 2
    assert reads.count == 1  # no expiry: served within the TTL
    grant_cache.clear()
    assert (await grant_cache.grant_map(ORG, "kim")).ended()
    assert (await grant_cache.grant_map(ORG, "kim")).rank("team") is None
    assert reads.count == 3


async def test_a_map_past_an_expiry_never_stands_in_for_a_failed_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every call reads again; a failed read may fall back to an entry younger than the
    # stale bound.
    monkeypatch.setattr(settings, "grant_cache_ttl_seconds", 0)
    reads = _Reads(
        _map(datetime.now(UTC) + timedelta(hours=1)),
        _map(datetime.now(UTC) - timedelta(seconds=1)),
    )
    monkeypatch.setattr(grant_cache, "_read", reads)
    await grant_cache.grant_map(ORG, "kim")
    reads.fail = True
    # The stand-in, short of its expiry.
    assert (await grant_cache.grant_map(ORG, "kim")).rank("team") == 2
    grant_cache.clear()
    reads.fail = False
    await grant_cache.grant_map(ORG, "kim")
    reads.fail = True
    with pytest.raises(BackendUnavailableError):
        await grant_cache.grant_map(ORG, "kim")


async def test_an_entry_that_ends_while_it_is_read_again_never_stands_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = datetime.now(UTC)
    clock = [start]

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return clock[0]

    monkeypatch.setattr(grant_cache, "datetime", _Clock)
    monkeypatch.setattr(settings, "grant_cache_ttl_seconds", 0)
    reads = _Reads(_map(start + timedelta(minutes=1)))
    monkeypatch.setattr(grant_cache, "_read", reads)
    await grant_cache.grant_map(ORG, "kim")
    reads.fail = True
    assert (await grant_cache.grant_map(ORG, "kim")).rank("team") == 2  # short of its expiry

    def expire() -> None:
        clock[0] = start + timedelta(minutes=2)

    # Past its expiry by the time the read fails, though not when the read began.
    reads.meanwhile = expire
    with pytest.raises(BackendUnavailableError):
        await grant_cache.grant_map(ORG, "kim")


# -- grants.create ------------------------------------------------------------------------


@pytest.fixture
def inserted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    async def _insert(row: dict[str, Any], **_: Any) -> None:
        rows.append(row)

    async def _same(org: str, subject: str) -> str:
        return subject

    monkeypatch.setattr(grants_repo, "find_active_grant", _none)
    monkeypatch.setattr(grants_repo, "insert_row", _insert)
    monkeypatch.setattr(grants_mod, "_enforce_code_ceiling", _none)
    monkeypatch.setattr("server.auth.aliases.canonical_subject", _same)
    return rows


def _create(**over: Any) -> GrantsCreateInput:
    return GrantsCreateInput(
        **{"org": ORG, "namespace": "ns", "subject": "bob", "role": "writer", **over}
    )


async def _none(*_a: Any, **_k: Any) -> None:
    return None


async def test_a_create_writes_the_expiry_and_reason_it_is_sent(
    inserted: list[dict[str, Any]],
) -> None:
    ends = datetime.now(UTC) + timedelta(days=7, microseconds=1)
    out = await grants_mod.handle_grants_create(_create(expires_at=ends, reason="incident 42"))
    stored = ends.replace(tzinfo=None, microsecond=0)
    assert out.expires_at == stored
    assert (inserted[0]["expires_at"], inserted[0]["reason"]) == (stored, "incident 42")
    # Over no live grant, a create that sends neither writes neither.
    out = await grants_mod.handle_grants_create(_create())
    assert out.expires_at is None
    assert (inserted[1]["expires_at"], inserted[1]["reason"]) == (None, "")


@pytest.mark.usefixtures("off_code_repos")
async def test_a_create_over_a_live_grant_keeps_what_it_does_not_send(
    inserted: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adding a person again, or a provisioning script's rerun, never makes a grant that
    ends last for good; `replace` writes the grant as sent."""
    ends = datetime(2031, 1, 2, 3, 4, 5)
    live = GrantState(
        role="writer",
        granted_by="ann",
        status="active",
        pending_role=None,
        pending_since=None,
        expires_at=ends.replace(tzinfo=UTC),  # as the Postgres head reads it
        reason="audit",
    )

    async def find_active_grant(*_a: Any, **_k: Any) -> GrantState:
        return live

    monkeypatch.setattr(grants_repo, "find_active_grant", find_active_grant)
    monkeypatch.setattr(grants_repo, "find_any_grant", find_active_grant)
    sooner = datetime(2030, 6, 1, tzinfo=UTC)
    outs = [
        await grants_mod.handle_grants_create(_create()),
        await grants_mod.handle_grants_create(_create(role="admin")),
        await grants_mod.handle_grants_create(_create(expires_at=sooner)),
        await grants_mod.handle_grants_create(_create(reason="on call")),
        await grants_mod.handle_grants_create(_create(replace=True)),
    ]
    written = [(r["role"], r["expires_at"], r["reason"]) for r in inserted]
    assert written == [
        ("writer", ends, "audit"),
        ("admin", ends, "audit"),
        ("writer", sooner.replace(tzinfo=None), "audit"),
        ("writer", ends, "on call"),
        ("writer", None, ""),
    ]
    assert [o.expires_at for o in outs] == [row[1] for row in written]


async def test_a_create_refuses_a_past_expiry_and_a_long_reason(
    inserted: list[dict[str, Any]],
) -> None:
    with pytest.raises(ValidationError, match="expires_at must be in the future"):
        await grants_mod.handle_grants_create(_create(expires_at=datetime.now(UTC)))
    with pytest.raises(ModelError):
        _create(reason="x" * 501)
    _create(reason="x" * 500)
    assert inserted == []


@pytest.mark.parametrize(
    "sent",
    [
        {"expires_at": datetime(2100, 1, 1, tzinfo=UTC)},  # EXPIRY_MAX, inside a DateTime
        {"expires_at": datetime(2200, 1, 1)},
        {"expires_at": datetime(1969, 12, 31, tzinfo=UTC)},  # before a DateTime's reach
        {"expires_at": "0001-01-01T00:00:00+05:00"},  # before datetime's own range in UTC
        {"reason": "a\x00b"},  # Postgres stores neither
        {"reason": "a\ud800b"},
    ],
)
def test_an_expiry_or_reason_one_store_cannot_keep_is_refused(sent: dict[str, Any]) -> None:
    from server.identity.api.models_grants import GrantsInviteInput

    with pytest.raises(ModelError):
        _create(**sent)
    with pytest.raises(ModelError):
        GrantsInviteInput(org=ORG, namespace="ns", to="bob", role="writer", **sent)
    _create(expires_at=datetime(2099, 12, 31, 23, 59, 59, tzinfo=UTC), reason="é ✓")


# -- the last admin ---------------------------------------------------------------------

LATER = datetime(2031, 1, 1)


def _admin(expires_at: datetime | None = None) -> GrantState:
    return GrantState(
        role="admin",
        granted_by="ops",
        status="active",
        pending_role=None,
        pending_since=None,
        expires_at=expires_at,
    )


@pytest.mark.parametrize(
    ("going", "lasting", "admins", "taken"),
    [
        ([None], 1, 1, "lasting"),  # the only admin
        ([None], 1, 2, "lasting"),  # another admin, but one that ends
        ([None], 2, 2, None),
        ([None, LATER], 1, 3, "lasting"),  # one person under two spellings
        ([None, LATER], 1, 2, "lasting"),
        ([LATER], 1, 2, None),  # an admin that ends goes; one with no expiry stays
        ([LATER], 0, 1, "admin"),  # the only admin, one that ends
        ([LATER], 0, 2, None),
    ],
)
async def test_the_last_admin_with_no_expiry_is_counted_apart(
    monkeypatch: pytest.MonkeyPatch,
    going: list[datetime | None],
    lasting: int,
    admins: int,
    taken: str | None,
) -> None:
    async def count(*_a: Any, lasting: bool = False, **_k: Any) -> int:
        return kept if lasting else admins

    kept = lasting
    monkeypatch.setattr(grants_repo, "count_active_admins", count)
    assert await grants_mod.last_admin_taken(ORG, "ns", [_admin(e) for e in going]) == taken


@pytest.mark.usefixtures("no_directory_ties", "off_code_repos")
@pytest.mark.parametrize("lasting", [1, 2])
async def test_an_expiry_for_the_last_admin_with_none_is_refused(
    monkeypatch: pytest.MonkeyPatch, lasting: int
) -> None:
    """A grant that ends would leave the namespace with no admin once it does: refused as
    lowering the last admin is, under the admins' claim."""
    from server.core.errors import PreconditionFailedError

    inserted: list[dict[str, Any]] = []
    claims: list[str] = []

    async def admin(*_a: Any, **_k: Any) -> GrantState:
        return _admin()

    async def insert(row: dict[str, Any], **_: Any) -> None:
        inserted.append(row)

    async def count(*_a: Any, lasting: bool = False, **_k: Any) -> int:
        return kept if lasting else 3

    @asynccontextmanager
    async def admins_claim(*_a: Any) -> AsyncIterator[None]:
        claims.append("admins")
        yield

    kept = lasting
    monkeypatch.setattr(grants_repo, "find_active_grant", admin)
    monkeypatch.setattr(grants_repo, "find_any_grant", admin)
    monkeypatch.setattr(grants_repo, "insert_row", insert)
    monkeypatch.setattr(grants_repo, "count_active_admins", count)
    monkeypatch.setattr(grants_mod, "admins_change", admins_claim)
    monkeypatch.setattr(grants_mod, "_enforce_code_ceiling", _none)
    ends = datetime.now(UTC) + timedelta(days=1)
    create = _create(subject="ann", role="admin", expires_at=ends)
    if lasting == 1:
        refusal = "the last admin of 'ns' whose grant does not expire; .* replace=true"
        with pytest.raises(PreconditionFailedError, match=refusal):
            await grants_mod.handle_grants_create(create)
        assert inserted == []
    else:
        await grants_mod.handle_grants_create(create)
        assert [(r["role"], r["expires_at"]) for r in inserted] == [
            ("admin", ends.replace(tzinfo=None, microsecond=0))
        ]
    assert claims == ["admins"]


@asynccontextmanager
async def _held(*_a: Any) -> AsyncIterator[None]:
    yield


@pytest.mark.parametrize(
    ("status", "decision", "role"),
    [
        ("active", "approve", "writer"),  # a member's request for more
        ("active", "reject", "viewer"),
        ("pending", "approve", "viewer"),  # a request with no access yet
        ("pending", "reject", "viewer"),
    ],
)
async def test_a_decision_on_a_request_keeps_the_grants_expiry_and_reason(
    inserted: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    decision: Literal["approve", "reject"],
    role: str,
) -> None:
    ends = datetime.now(UTC).replace(tzinfo=None, microsecond=0) + timedelta(days=7)
    asked = GrantState(
        role="viewer",
        granted_by="ann",
        status=status,
        pending_role="writer" if status == "active" else None,
        pending_since=None,
        expires_at=ends,
        reason="audit",
    )

    async def find_any_grant(*_a: Any, **_k: Any) -> GrantState:
        return asked

    monkeypatch.setattr(grants_repo, "find_any_grant", find_any_grant)
    monkeypatch.setattr(grants_mod, "grant_change", _held)
    await grants_mod.handle_grants_approve(
        GrantsApproveInput(org=ORG, namespace="ns", subject="bob", decision=decision)
    )
    (row,) = inserted
    assert (row["role"], row["expires_at"], row["reason"]) == (role, ends, "audit")


# -- rewrites -----------------------------------------------------------------------------

ENDS = datetime(2031, 1, 2, 3, 4, 5)
LIVE = {
    "org": ORG,
    "namespace": "ns",
    "subject": "bob",
    "role": "writer",
    "status": "active",
    "granted_at": datetime(2030, 12, 30),
    "granted_by": "ann",
    "revoked_at": None,
    "pending_role": None,
    "pending_since": None,
    "expires_at": ENDS,
    "reason": "contractor Bob Jones",
    "version": 5,
}


@pytest.fixture
def rewrites(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The rows revoke_subject and forget_granter write over bob's one live row (`LIVE`),
    granted by ann with an expiry and a reason."""
    written: list[dict[str, Any]] = []

    async def live_rows_of(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [] if written else [LIVE]

    async def one_row(*_a: Any, **_k: Any) -> dict[str, Any]:
        return LIVE

    async def rows_granted_by(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [LIVE]

    async def insert_row(row: dict[str, Any], **_: Any) -> None:
        written.append(row)

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(grants_repo, "live_rows_of", live_rows_of)
    monkeypatch.setattr(grants_repo, "newest_row", one_row)
    monkeypatch.setattr(grants_repo, "rows_granted_by", rows_granted_by)
    monkeypatch.setattr(grants_repo, "insert_row", insert_row)
    monkeypatch.setattr(grants_mod, "grant_change", _held)
    monkeypatch.setattr(audit, "emit", nothing)
    monkeypatch.setattr(grant_cache, "changed", nothing)
    return written


async def test_a_revoke_carries_the_expiry_and_reason(rewrites: list[dict[str, Any]]) -> None:
    assert await grants_mod.revoke_subject(ORG, "bob", actor="ops") == 1
    (row,) = rewrites
    assert row["revoked_at"] is not None
    assert row == {**LIVE, "revoked_at": row["revoked_at"], "version": row["version"]}


async def test_an_erasures_revoke_blanks_the_reason(rewrites: list[dict[str, Any]]) -> None:
    assert await grants_mod.revoke_subject(ORG, "bob", actor="ops", erasure=True) == 1
    (row,) = rewrites
    assert row["revoked_at"] is not None
    assert row == {**LIVE, "reason": "", "revoked_at": row["revoked_at"], "version": row["version"]}


async def test_a_forgotten_granter_takes_its_reason_with_it(rewrites: list[dict[str, Any]]) -> None:
    assert await grants_mod.forget_granter(ORG, "ann") == 1
    (row,) = rewrites
    assert row == {**LIVE, "granted_by": "", "reason": "", "version": row["version"]}


def test_a_maintainer_copy_ends_when_its_source_does() -> None:
    from server.code.app.index import maintainers

    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    ends = now + timedelta(days=2)
    copied = f"{maintainers.GRANTED_BY_PREFIX}code-main"

    def row(ns: str, subject: str, granted_by: str, expires_at: datetime | None) -> dict[str, Any]:
        return maintainers._row(
            ORG, ns, subject, granted_by=granted_by, now=now, expires_at=expires_at
        )

    branches = ["code-main", "code-next", "code-old"]
    rows = [
        *(row("code-main", s, "ops", ends) for s in ("ann", "bob", "cy")),
        # bob's copy outlasts his grant, cy's ends with it, and ann has none yet.
        row("code-next", "bob", copied, None),
        row("code-next", "cy", copied, ends),
    ]
    planned = maintainers._plan_mirrors(ORG, rows, branches, ["code-next"], branches)
    assert sorted(
        (r["subject"], r["granted_by"], r["expires_at"], r["reason"]) for r in planned
    ) == [
        ("ann", copied, ends, ""),
        ("bob", copied, ends, ""),
    ]


def test_a_maintainer_copy_lasts_as_long_as_the_subjects_longest_source() -> None:
    """A newer grant that ends is no reason for a copy to end while an older one with no
    expiry stands, and a copy once written from it is no removal after it ends."""
    from server.code.app.index import maintainers

    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    prefix, branches = maintainers.GRANTED_BY_PREFIX, ["code-a", "code-b", "code-c"]

    def row(ns: str, granted_by: str, expires_at: datetime | None, version: int) -> dict[str, Any]:
        return maintainers._row(
            ORG, ns, "sam", granted_by=granted_by, now=now, expires_at=expires_at, version=version
        )

    lasting = row("code-a", "ops", None, 100)
    planned = maintainers._plan_mirrors(
        ORG,
        [lasting, row("code-b", "ops", now + timedelta(days=1), 200)],
        branches,
        ["code-c"],
        branches,
    )
    assert [(r["granted_by"], r["expires_at"]) for r in planned] == [(f"{prefix}code-a", None)]
    past = now - timedelta(seconds=1)
    ended = [lasting, row("code-b", "ops", past, 200), row("code-c", f"{prefix}code-b", past, 250)]
    planned = maintainers._plan_mirrors(ORG, ended, branches, ["code-c"], branches)
    assert [(r["granted_by"], r["expires_at"]) for r in planned] == [(f"{prefix}code-a", None)]


async def test_the_sdk_sends_an_expiry_and_reason_only_when_given() -> None:
    from types import SimpleNamespace

    from loom.grants import GrantsClient

    sent: list[dict[str, Any]] = []

    class _Transport:
        async def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
            assert path == "/v1/grants.create"
            sent.append(body)
            return {}

    grants = GrantsClient(SimpleNamespace(org=ORG, namespace="ns", transport=_Transport()))  # type: ignore[arg-type]
    ends = datetime(2031, 1, 2, 3, 4, 5, tzinfo=UTC)
    await grants.create("bob", "viewer", expires_at=ends, reason="audit")
    await grants.create("bob", "viewer")
    assert (sent[0]["expires_at"], sent[0]["reason"]) == ("2031-01-02T03:04:05+00:00", "audit")
    assert "expires_at" not in sent[1] and "reason" not in sent[1]
