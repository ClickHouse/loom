"""The platform-admin listings that name no org keep to the orgs that admit the caller.

`bots.list` lists the bots of each org in which the acted-for decision does not refuse
the caller, each whole. `revocations` leaves out each row that names an org that refuses
the caller (an org admin removal there, a row whose subject is an end user of that org)
in its statement, so `limit` counts listed rows, and lists every row that names no org.
`workers.status` lists under `code_doc_anchors.repositories` the repositories of the orgs
that admit the caller, and its cap counts listed rows. A decision that cannot be read in
one org answers 503 for `bots.list` and `revocations`, and leaves `repositories` absent
from a `workers.status` that still answers. With auth off nothing is left out."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth import login, machines, revocation, scim
from server.auth.jwt import mint_token
from server.code.app import memory_links as code
from server.code.domain.index.state import StateEntry
from server.core.errors import register_exception_handler
from server.core.principals import org_of_end_user_revocation
from server.identity.app import admin_account_routes
from server.insights.app import admin_routes
from server.knowledge.app import anchor_pass
from server.knowledge.domain.anchor_check import PASS_KEY, PassDetail
from server.workers import status_store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_BOTS = (("acme-ci", "acme"), ("globex-ci", "globex"), ("globex-old", "globex"))


def _bot(name: str, org: str) -> dict[str, Any]:
    return {
        "name": name,
        "org": org,
        "active": 1,
        "ns_roles": [("payroll", "writer")],
        "has_key": 1,
        "issuer": "",
        "audience": "",
        "claims": {},
        "agent_claim": "",
        "jwks_uri": "",
        "max_token_s": 3600,
        "max_agents": 1000,
        "max_access_token_s": 3600,
        "platform_admin": 0,
        "updated_by": "cli:root",
    }


@pytest.fixture(autouse=True)
def auth_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Auth on and a registry of three bots. No org refuses the caller until a case calls
    `_refusing`."""

    async def listed() -> list[dict[str, Any]]:
        return [_bot(name, org) for name, org in _BOTS]

    monkeypatch.setattr(machines, "listed", listed)
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    _refusing(monkeypatch)


def _refusing(
    monkeypatch: pytest.MonkeyPatch, *refused: str, unreadable: str = ""
) -> list[str | None]:
    """SCIM provisioning refusing the caller in `refused` and unreadable in `unreadable`;
    the orgs it is asked in. The admin gate's own check names no org and passes."""
    asked: list[str | None] = []

    async def refuses(auth: Any, *, org: str | None = None) -> bool:
        asked.append(org)
        if org is not None and org == unreadable:
            raise login.SignInUnavailable("provisioning is unavailable")
        return org in refused

    monkeypatch.setattr(scim, "refuses_auth", refuses)
    return asked


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(admin_account_routes.router)
    app.include_router(admin_routes.admin_router)
    register_exception_handler(app)
    return TestClient(app)


def _as_admin() -> dict[str, str]:
    token = mint_token(subject="ops", org="acme", namespaces=["*"], roles=["platform_admin"])
    return {"Authorization": f"Bearer {token}"}


def _bots(answer: Any) -> list[str]:
    assert answer.status_code == 200, answer.text
    return [b["name"] for b in answer.json()["bots"]]


# ---- bots.list -------------------------------------------------------------------


def test_the_bot_listing_keeps_to_the_orgs_that_admit_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _refusing(monkeypatch, "globex")
    answer = _client().post("/v1/admin/bots.list", headers=_as_admin())
    assert _bots(answer) == ["acme-ci"]
    # A listed bot is whole: its registered role is on the answer.
    assert answer.json()["bots"][0]["namespace_roles"] == ["payroll=writer"]
    # Each org of the registry is asked once, after the gate's own check.
    assert asked == [None, "acme", "globex"]


def test_the_bot_listing_answers_503_when_one_orgs_decision_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _refusing(monkeypatch, unreadable="globex")
    answer = _client().post("/v1/admin/bots.list", headers=_as_admin())
    assert answer.status_code == 503, answer.text
    assert "bots" not in answer.json()


def test_with_auth_off_the_bot_listing_is_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: False)
    _refusing(monkeypatch, "globex")
    assert _bots(_client().post("/v1/admin/bots.list")) == [name for name, _ in _BOTS]


# ---- revocations -----------------------------------------------------------------

_OA = revocation.CUTOFF_PREFIX + revocation.ORG_ADMIN_PREFIX
# Every stored key form, oldest first: (key, the org it names, '' for none, None for an
# org that cannot be told).
_KEYS = (
    ("jti-1", ""),
    ("ann@acme.example", ""),
    (revocation.CUTOFF_PREFIX + "bob@acme.example", ""),
    (revocation.SCIM_PREFIX + "cy@globex.example", ""),
    (_OA + "acme/al@acme.example", "acme"),
    (_OA + "globex/gil@globex.example", "globex"),
    ("acme/user:u-1", "acme"),
    (revocation.CUTOFF_PREFIX + "acme/user:u-2", "acme"),
    (revocation.SCIM_PREFIX + "acme/user:u-3", "acme"),
    ("globex/user:u-77", "globex"),
    (revocation.CUTOFF_PREFIX + "globex/user:u-78", "globex"),
    (revocation.SCIM_PREFIX + "globex/user:u-79", "globex"),
    # Neither names an org: an id is lowercase, and a group is not an end user.
    ("globex/user:U-80", ""),
    ("globex/group:g-1", ""),
    # An org admin removal's key with no `/` after its org, which no writer stores: its
    # org cannot be told, so no caller is admitted to it.
    (_OA + "globex", None),
)


def _stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keys: Any = _KEYS) -> KeptCH:
    """`loom.revoked_tokens` holding one unexpired row per key, each a second newer than
    the one before it, as the client the revocation reads use."""
    kept = KeptCH(tmp_path, ddl("revoked_tokens"))
    rows = [
        {
            "jti": key,
            "revoked_at": f"2026-01-01 00:00:{second:02d}.000",
            "expires_at": "2105-01-01 00:00:00.000",
            "revoked_by": "admin:ops",
            "version": second + 1,
        }
        for second, (key, _) in enumerate(keys)
    ]
    asyncio.run(kept.insert("loom.revoked_tokens", rows))
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    return kept


def _subject(key: str) -> str:
    """The subject a listed row carries for a stored key."""
    if key.startswith(_OA):
        return key.removeprefix(_OA).partition("/")[2]
    return key.removeprefix(revocation.CUTOFF_PREFIX).removeprefix(revocation.SCIM_PREFIX)


def _listed(answer: Any) -> list[tuple[str, str, str]]:
    """(kind, subject, org or '') of each listed row, in the answer's order."""
    assert answer.status_code == 200, answer.text
    return [(r["kind"], r["jti"], r.get("org", "")) for r in answer.json()["revocations"]]


def _rows_of(keys: Any) -> list[tuple[str, str, str]]:
    """What the listing answers for `keys`, newest first."""
    out = []
    for key, _ in reversed(keys):
        kind, org = "revocation", ""
        if key.startswith(_OA):
            kind, org = "org_admin", key.removeprefix(_OA).partition("/")[0]
        elif key.startswith(revocation.CUTOFF_PREFIX):
            kind = "cutoff"
        elif key.startswith(revocation.SCIM_PREFIX):
            kind = "scim"
        out.append((kind, _subject(key), org))
    return out


@needs_clickhouse
def test_the_revocations_leave_out_the_rows_that_name_a_refusing_org(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stored(tmp_path, monkeypatch)
    asked = _refusing(monkeypatch, "globex")
    answer = _client().get("/v1/admin/revocations", headers=_as_admin())
    assert _listed(answer) == _rows_of([(k, org) for k, org in _KEYS if org in ("", "acme")])
    # Each org a row names is asked once.
    assert asked == [None, "acme", "globex"]


@needs_clickhouse
def test_the_revocations_limit_counts_listed_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The two newest rows name the refusing org: a page of two holds the two newest of
    the others."""
    keys = (
        ("jti-1", ""),
        ("ann@acme.example", ""),
        (_OA + "acme/al@acme.example", "acme"),
        (_OA + "globex/gil@globex.example", "globex"),
        ("globex/user:u-77", "globex"),
    )
    _stored(tmp_path, monkeypatch, keys)
    _refusing(monkeypatch, "globex")
    answer = _client().get("/v1/admin/revocations?limit=2", headers=_as_admin())
    assert _listed(answer) == _rows_of(keys[1:3])


class _OneRow:
    """A client that keeps the parameters of each statement it is sent, names `org` to
    the statement of the named orgs, and answers the listing with the one row under
    `key`, which names `org`, when the listing binds no orgs or binds `org`."""

    def __init__(self, org: str, key: str) -> None:
        self.org, self.key = org, key
        self.sent: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        bound = dict(params or {})
        self.sent.append(bound)
        if "SELECT DISTINCT" in sql:
            return [{"org": self.org}]
        if self.org not in bound.get("orgs", [self.org]):
            return []
        at = datetime(2026, 1, 2, tzinfo=UTC)
        return [{"jti": self.key, "revoked_at": at, "expires_at": at, "revoked_by": "admin:ops"}]


def test_a_subject_and_a_since_narrow_the_rows_of_the_admitted_orgs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`?subject=` and `?since=` narrow the listing beside the orgs. A subject whose rows
    name an org that refuses the caller answers as a subject with no revocation."""
    subject, since = "globex/user:u-77", datetime(2026, 1, 1, tzinfo=UTC)
    store = _OneRow("globex", subject)
    monkeypatch.setattr("server.core.ch.get_client", lambda: store)
    query = {"subject": subject, "since": since.isoformat()}

    asked = _refusing(monkeypatch, "globex")
    answer = _client().get("/v1/admin/revocations", params=query, headers=_as_admin())
    assert _listed(answer) == []
    assert asked == [None, "globex"]
    named, listed = store.sent
    for bound in (named, listed):  # both statements read the subject's rows since `since`
        assert bound["keys"] == revocation._keys_of([subject])
        assert (bound["subject"], bound["since"]) == (subject, since)
    assert "orgs" not in named and listed["orgs"] == []

    # The same call from a caller the org admits binds the org and lists the row.
    store.sent.clear()
    _refusing(monkeypatch)
    answer = _client().get("/v1/admin/revocations", params=query, headers=_as_admin())
    assert _listed(answer) == [("revocation", subject, "")]
    assert store.sent[1]["orgs"] == ["globex"]


@needs_clickhouse
def test_with_no_org_admitted_the_listings_keep_the_rows_that_name_no_org(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stored(tmp_path, monkeypatch)
    _refusing(monkeypatch, "acme", "globex")
    client = _client()
    assert _bots(client.post("/v1/admin/bots.list", headers=_as_admin())) == []
    answer = client.get("/v1/admin/revocations", headers=_as_admin())
    assert _listed(answer) == _rows_of([(k, org) for k, org in _KEYS if org == ""])


@needs_clickhouse
def test_the_revocations_answer_503_when_one_orgs_decision_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stored(tmp_path, monkeypatch)
    _refusing(monkeypatch, unreadable="globex")
    answer = _client().get("/v1/admin/revocations", headers=_as_admin())
    assert answer.status_code == 503, answer.text
    assert "revocations" not in answer.json()


@needs_clickhouse
def test_with_auth_off_every_revocation_is_listed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: False)
    _stored(tmp_path, monkeypatch)
    _refusing(monkeypatch, "globex")
    assert _listed(_client().get("/v1/admin/revocations")) == _rows_of(_KEYS)


@needs_clickhouse
async def test_the_statements_org_is_the_handlers_for_every_stored_key_form(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The statement and the row builder name the same org for a key a writer stores: the
    org of an org admin removal's row, and of any other row the org of its end user
    subject. A removal's key with no `/` has no org in the statement."""
    kept = KeptCH(tmp_path, ddl("revoked_tokens"))
    await kept.insert(
        "loom.revoked_tokens",
        [
            {"jti": key, "expires_at": "2105-01-01 00:00:00.000", "version": n + 1}
            for n, (key, _) in enumerate(_KEYS)
        ],
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    in_statement = {
        r["jti"]: r["org"]
        for r in await kept.query_all(
            f"SELECT jti, {revocation._NAMED_ORG} AS org FROM loom.revoked_tokens FINAL",
            revocation._NAMED_ORG_PARAMS,
        )
    }
    assert in_statement == dict(_KEYS)
    by_handler = {
        (r["kind"], r["jti"]): r["org"]
        if r["kind"] == "org_admin"
        else org_of_end_user_revocation(r["jti"])
        for r in await revocation.list_active()
    }
    stored = [(key, org) for key, org in _KEYS if org is not None]
    assert by_handler == {
        **{
            (kind, subject): org
            for (_, org), (kind, subject, _) in zip(reversed(stored), _rows_of(stored), strict=True)
        },
        ("org_admin", ""): "globex",  # the row builder reads the whole rest as the org
    }
    assert sorted(await revocation.named_orgs()) == ["acme", "globex"]


# ---- workers.status --------------------------------------------------------------


def _passes(monkeypatch: pytest.MonkeyPatch, details: dict[tuple[str, str], PassDetail]) -> None:
    """The document anchor pass details `workers.status` reads, and nothing stored for
    any worker."""

    async def state_rows(keys: Any, **_: Any) -> Any:
        return {PASS_KEY: {k: StateEntry(detail=d.to_json()) for k, d in details.items()}}, 0

    async def counts(pairs: Any, *, since_s: int) -> dict[Any, Any]:
        return {}

    async def latest_rows(**_: Any) -> list[dict[str, Any]]:
        return []

    async def counts_reading(worker: str, **_: Any) -> dict[str, Any]:
        return {"passes": 0}

    monkeypatch.setattr(code, "state_rows_for_keys", state_rows)
    monkeypatch.setattr(anchor_pass, "repo_for_namespace", lambda org, cns: None)
    monkeypatch.setattr(anchor_pass.document_marks, "repository_counts", counts)
    monkeypatch.setattr(status_store, "latest_rows", latest_rows)
    monkeypatch.setattr(status_store, "counts_reading", counts_reading)


_TWO_ORGS = {
    ("acme", "code-acme-app"): PassDetail(outcome="ok", head="a" * 40),
    ("globex", "code-globex-app"): PassDetail(outcome="failed", head="b" * 40, error="GitError"),
}


def _anchors(answer: Any) -> dict[str, Any]:
    assert answer.status_code == 200, answer.text
    workers = answer.json()["workers"]
    assert workers["embedding_worker"]["state"]  # the rest of the status answers
    return workers["code_doc_anchors"]


def test_workers_status_lists_the_repositories_of_admitted_orgs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _passes(monkeypatch, _TWO_ORGS)
    asked = _refusing(monkeypatch, "globex")
    entry = _anchors(_client().get("/v1/admin/workers.status", headers=_as_admin()))
    assert [(r["org"], r["code_namespace"]) for r in entry["repositories"]] == [
        ("acme", "code-acme-app")
    ]
    assert asked == [None, "acme", "globex"]


def test_the_repository_cap_counts_listed_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Failing repositories lead the list: more of them than the cap in an org that
    refuses the caller do not push out the one repository the caller may read."""
    failing = {
        ("globex", f"code-globex-{n}"): PassDetail(outcome="failed", head="b" * 40)
        for n in range(anchor_pass.REPOSITORY_ROWS_MAX + 1)
    }
    _passes(monkeypatch, {**failing, ("acme", "code-acme-app"): PassDetail(outcome="ok")})
    _refusing(monkeypatch, "globex")
    entry = _anchors(_client().get("/v1/admin/workers.status", headers=_as_admin()))
    assert [(r["org"], r["code_namespace"]) for r in entry["repositories"]] == [
        ("acme", "code-acme-app")
    ]


def test_an_unreadable_decision_leaves_the_repositories_out_of_a_status_that_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _passes(monkeypatch, _TWO_ORGS)
    _refusing(monkeypatch, unreadable="globex")
    entry = _anchors(_client().get("/v1/admin/workers.status", headers=_as_admin()))
    assert "repositories" not in entry


def test_with_no_org_admitted_workers_status_lists_no_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _passes(monkeypatch, _TWO_ORGS)
    _refusing(monkeypatch, "acme", "globex")
    entry = _anchors(_client().get("/v1/admin/workers.status", headers=_as_admin()))
    assert entry["repositories"] == []


def test_with_auth_off_workers_status_lists_every_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: False)
    _passes(monkeypatch, _TWO_ORGS)
    _refusing(monkeypatch, "globex")
    entry = _anchors(_client().get("/v1/admin/workers.status"))
    assert sorted(r["org"] for r in entry["repositories"]) == ["acme", "globex"]
