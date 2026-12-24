"""The orgs a ClickHouse-only deployment's configuration names get a row in its own org
directory at startup (`local_orgs.configure`), and the host makes an org's first admin with
`loom org admin add` (docs/architecture/cells.md, "With no router"). The same steps run on a
real ClickHouse in tests/integration/test_org_owner_claims_ch.py."""

from __future__ import annotations

import argparse
import asyncio
import getpass
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server import boot
from server.auth import local_orgs, org_claims
from server.cli import org as org_cli
from server.core import cell, org_admins, org_registry
from server.core.errors import OrgExistsError
from server.identity.store import namespaces as namespaces_repo
from server.observability import audit
from server.settings import settings
from tests.unit.claims_fake import memory_claims
from tests.unit.lifespan_calls import lifespan_calls


class _Tables:
    """ClickHouse's `loom.org_directory` and `loom.org_admins`: every insert kept, FINAL
    answering the row of the highest version. A read yields first, so two starts both read
    before either takes the lease."""

    def __init__(self) -> None:
        self.inserts: dict[str, list[dict[str, Any]]] = {
            local_orgs.TABLE: [],
            org_admins.TABLE: [],
        }
        self.audited: list[tuple[str, dict[str, Any]]] = []

    def _head(self, table: str, **key: str) -> dict[str, Any] | None:
        mine = [r for r in self.inserts[table] if all(r[k] == v for k, v in key.items())]
        return max(mine, key=lambda r: r["version"], default=None)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        await asyncio.sleep(0)
        assert params is not None
        if "loom.org_directory FINAL" in sql:
            return self._head(local_orgs.TABLE, org=params["org"])
        assert "loom.org_admins FINAL" in sql
        return self._head(org_admins.TABLE, org=params["org"], subject=params["subject"])

    async def insert(self, table: str, rows: list[dict[str, Any]], *_a: Any, **_k: Any) -> None:
        self.inserts[table] += [dict(r) for r in rows]


@pytest.fixture
def tables(monkeypatch: pytest.MonkeyPatch) -> _Tables:
    """No router under the ClickHouse authority, auth on, its two tables in `_Tables`,
    leases in memory and audit rows in `tables.audited`."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(settings, "jwt_secret", "s" * 40)
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example")
    fake = _Tables()
    monkeypatch.setattr(local_orgs, "get_client", lambda: fake)
    monkeypatch.setattr(org_admins, "get_client", lambda: fake)
    memory_claims(monkeypatch)

    async def _emit(event_type: str, **kw: Any) -> str:
        fake.audited.append((event_type, kw))
        return ""

    monkeypatch.setattr(audit, "emit", _emit)
    assert org_admins.local() and org_registry.gates_locally()
    return fake


async def test_starts_together_write_one_config_row_with_no_claim_and_keep_an_existing_row(
    tables: _Tables,
) -> None:
    made = await local_orgs.create(
        "beta", "Beta", "admin", "root", nonce="", claim_hash=b"\x01" * 32, claim_ttl_s=60
    )
    written = await asyncio.gather(
        local_orgs.configure({"acme", "beta", "-", "*", ""}), local_orgs.configure({"acme"})
    )
    assert sorted(written[0] + written[1]) == ["acme"]
    rows = tables.inserts[local_orgs.TABLE]
    assert [r["org"] for r in rows] == ["beta", "acme"]
    assert await local_orgs.get("beta") == made  # kept as org.create wrote it
    acme = rows[1]
    assert {k: acme[k] for k in ("display_name", "origin", "state", "version")} == {
        "display_name": "acme",
        "origin": "config",
        "state": "active",
        "version": 1,
    }
    assert (acme["request_hash"], acme["owner_claim_sha256"], acme["owner_claim_version"]) == (
        "",
        "",
        0,
    )
    assert acme["owner_claim_expires_at"] is None and acme["claimed_at"] is None
    # No claim matches a row that holds none, the empty one included.
    found = await local_orgs.claimable("acme")
    assert found is not None and found.claim_hash is None
    assert not found.admits("") and not found.admits(org_admins.secret("acme", b"", 0))
    assert [(e, kw["subject"]) for e, kw in tables.audited] == [
        ("org.create", {"origin": "admin"}),
        ("org.create", {"origin": "config"}),
    ]
    # A later start reads the row and takes no lease for it.
    assert await local_orgs.configure({"acme"}) == []
    assert len(tables.inserts[local_orgs.TABLE]) == 2


async def test_org_create_of_a_configured_org_names_the_reissue_and_the_reissue_serves_it(
    tables: _Tables,
) -> None:
    await local_orgs.configure({"acme"})
    with pytest.raises(OrgExistsError, match="reissue_owner_claim"):
        await org_claims.create("acme", "acme", "admin", "root")
    row, claim = await org_claims.reissue("acme", 1, "root")
    assert (row["origin"], row["owner_claim_version"], row["version"]) == ("config", 1, 2)
    found = await local_orgs.claimable("acme")
    assert found is not None and found.admits(claim) and not found.binds_email


async def test_the_boot_step_writes_the_configured_orgs_and_the_sign_up_org_only_where_it_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written: list[set[str]] = []

    async def _configure(orgs: Any) -> list[str]:
        written.append(set(orgs))
        return []

    monkeypatch.setattr(local_orgs, "configure", _configure)
    monkeypatch.setattr(cell, "configured_orgs_here", lambda: {"code-org", "jit-org"})
    monkeypatch.setattr(settings, "self_signup_org", "dev")
    monkeypatch.setattr(org_registry, "gates_locally", lambda: False)
    await boot.configure_org_directory()
    assert written == []
    monkeypatch.setattr(org_registry, "gates_locally", lambda: True)
    monkeypatch.setattr(boot, "ensure_default_namespace", AsyncMock())
    await boot.write_configured_rows()
    assert written == [{"code-org", "jit-org", "dev"}]
    # Before the process decides whether it runs the workers, and after the step that
    # hands the operator's code and tracker orgs to `configured_orgs_here`.
    calls = lifespan_calls()
    step = calls.index("boot.write_configured_rows")
    assert calls.index("boot.require_storage_authority") < step
    assert step < calls.index("_leader.decide_supervisor")


# -- loom org admin add ------------------------------------------------------------------


def _parsed(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    org_cli.register_org_cli(parser.add_subparsers())
    return parser.parse_args(["org", "admin", "add", *argv])


@pytest.fixture
def host(tables: _Tables, monkeypatch: pytest.MonkeyPatch) -> _Tables:
    """`loom org admin add` run on the host as `ops`, ann holding an account of acme."""

    async def _holds(org: str, subject: str, **_: Any) -> bool:
        return (org, subject) == ("acme", "ann")

    monkeypatch.setattr(namespaces_repo, "holds_account", _holds)
    monkeypatch.setattr(getpass, "getuser", lambda: "ops")
    monkeypatch.setattr(org_cli, "run_connected", lambda run, **_: asyncio.run(run(None)))
    return tables


def test_the_host_makes_an_account_its_orgs_admin_audited_in_the_org(
    host: _Tables, capsys: pytest.CaptureFixture[str]
) -> None:
    assert org_cli._cmd_admin_add(_parsed("--org", "acme", "--subject", "ann")) == 0
    assert "ann is an org admin of acme" in capsys.readouterr().out
    assert asyncio.run(org_admins.is_admin("acme", "ann"))
    assert host.audited == [
        (
            "org_admin.granted",
            {
                "org": "acme",
                "namespace": "-",
                "actor": "operator:ops",
                "subject": {"subject": "ann", "changed": True},
            },
        )
    ]
    # Again: nothing changes, and the answer says so.
    assert org_cli._cmd_admin_add(_parsed("--org", "acme", "--subject", "ann")) == 0
    assert "ann is already an org admin" in capsys.readouterr().out
    assert len(host.inserts[org_admins.TABLE]) == 1


def test_the_host_refuses_a_subject_with_no_account_in_the_org(
    host: _Tables, capsys: pytest.CaptureFixture[str]
) -> None:
    assert org_cli._cmd_admin_add(_parsed("--org", "acme", "--subject", "bob")) == 2
    assert "holds no account in org 'acme'" in capsys.readouterr().err
    assert host.inserts[org_admins.TABLE] == []


def test_the_host_issues_an_owner_claim_for_a_configured_org(
    host: _Tables, capsys: pytest.CaptureFixture[str]
) -> None:
    asyncio.run(local_orgs.configure({"acme"}))
    assert org_cli._cmd_admin_add(_parsed("--org", "acme", "--claim")) == 0
    out = capsys.readouterr().out
    claim = out.split("owner claim of org acme: ", 1)[1].split("\n", 1)[0]
    assert "https://loom.example/org/claim" in out
    found = asyncio.run(local_orgs.claimable("acme"))
    assert found is not None and found.admits(claim)
    assert found.expires_at is not None and found.expires_at > datetime.now(UTC)
    reissued = host.audited[-1]
    assert reissued[0] == "org.update" and reissued[1]["actor"] == "operator:ops"
    assert reissued[1]["subject"]["reissued"] is True
    # An org the directory does not hold has no claim to issue.
    assert org_cli._cmd_admin_add(_parsed("--org", "gone", "--claim")) == 2
    assert "has no org 'gone'" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("cell_name", "authority", "argv", "named"),
    [
        ("", "postgres", ("--subject", "ann"), "loom mint-token --roles org_admin"),
        ("", "postgres", ("--claim",), "loom mint-token --roles org_admin"),
        ("eu-1", "postgres", ("--claim",), "pass --subject"),
    ],
)
def test_the_host_refuses_where_it_keeps_no_rows_it_could_write(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cell_name: str,
    authority: str,
    argv: tuple[str, ...],
    named: str,
) -> None:
    monkeypatch.setattr(settings, "cell", cell_name)
    monkeypatch.setattr(settings, "storage_authority", authority)

    def _no_connect(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a refused command connects to nothing")

    monkeypatch.setattr(org_cli, "run_connected", _no_connect)
    assert org_cli._cmd_admin_add(_parsed("--org", "acme", *argv)) == 2
    assert named in capsys.readouterr().err


def test_the_command_takes_a_subject_or_a_claim_never_both_nor_neither() -> None:
    assert _parsed("--org", "acme", "--claim").claim
    assert _parsed("--org", "acme", "--subject", "ann").subject == "ann"
    for argv in (("--org", "acme"), ("--org", "acme", "--claim", "--subject", "ann")):
        with pytest.raises(SystemExit):
            _parsed(*argv)
