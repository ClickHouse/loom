"""The orgs a ClickHouse-only deployment's configuration names get a row in its own org
directory at startup (`local_orgs.configure`), and the host makes an org's first admin with
`loom org admin add` (docs/architecture/cells.md, "With no router"). The same steps run on a
real ClickHouse in tests/integration/test_org_owner_claims_ch.py."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import re
import shlex
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jwt as pyjwt
import pytest

import server.cli as cli
from server import boot
from server.auth import local_orgs, org_claims
from server.cli import access
from server.cli import org as org_cli
from server.core import cell, leases, org_admins, org_registry, rmt_carry
from server.core.errors import OrgExistsError
from server.identity.app import org_admin_changes
from server.identity.store import namespaces as namespaces_repo
from server.observability import audit
from server.settings import DEV_JWT_SECRET, settings
from tests.unit.claims_fake import memory_claims
from tests.unit.lifespan_calls import lifespan_calls


class _Tables:
    """ClickHouse's `loom.org_directory` and `loom.org_admins`: every insert kept, FINAL
    answering the row of the highest version. A read yields first, so two starts both read
    before either takes the lease. `absorbing` holds the absorbs not landed (record key ->
    orgs), and `settled` each lease taken, with settle_writes."""

    def __init__(self) -> None:
        self.inserts: dict[str, list[dict[str, Any]]] = {
            local_orgs.TABLE: [],
            org_admins.TABLE: [],
        }
        self.audited: list[tuple[str, dict[str, Any]]] = []
        self.leases_taken: list[str] = []
        self.settled: list[tuple[str, bool]] = []
        self.absorbing: dict[str, list[str]] = {}
        self.absorb_reads = 0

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

    async def query_all(self, sql: str, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
        assert "loom.move_partitions" in sql and "loom.deployment_moves" in sql
        self.absorb_reads += 1
        return [
            {"move_id": key, "orgs": json.dumps(orgs), "source": "http://b"}
            for key, orgs in self.absorbing.items()
        ]

    async def insert(self, table: str, rows: list[dict[str, Any]], *_a: Any, **_k: Any) -> None:
        self.inserts[table] += [dict(r) for r in rows]


@pytest.fixture
def tables(monkeypatch: pytest.MonkeyPatch) -> _Tables:
    """No router under the ClickHouse authority, auth on, its two tables in `_Tables`,
    leases in memory (each take in `tables.leases_taken`) and audit rows in
    `tables.audited`."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(settings, "jwt_secret", "s" * 40)
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example")
    fake = _Tables()
    monkeypatch.setattr(local_orgs, "get_client", lambda: fake)
    monkeypatch.setattr(org_admins, "get_client", lambda: fake)
    fake.leases_taken = memory_claims(monkeypatch).taken
    holding = leases.holding

    def _holding(name: str, **kw: Any) -> Any:
        fake.settled.append((name, kw.get("settle_writes", False)))
        return holding(name, **kw)

    async def _emit(event_type: str, **kw: Any) -> str:
        fake.audited.append((event_type, kw))
        return ""

    monkeypatch.setattr(leases, "holding", _holding)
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
    # The start's audit row is the deployment's, which no absorb copies or deletes.
    assert [(e, kw["org"], kw["actor"], kw["subject"]) for e, kw in tables.audited] == [
        ("org.create", "beta", "root", {"origin": "admin"}),
        ("org.create", "-", "-", {"org": "acme", "origin": "config"}),
    ]
    # Each write settles its insert before the lease is free, so an absorb's pass that
    # takes the lease next reads the row (`instance_absorb._drop_started`).
    assert sorted(tables.settled) == [
        ("org-directory:acme", True),
        ("org-directory:acme", True),
        ("org-directory:beta", True),
    ]
    # A later start reads the row, and takes no lease for it and reads no absorb.
    taken, absorb_reads = len(tables.leases_taken), tables.absorb_reads
    assert await local_orgs.configure({"acme"}) == []
    assert (len(tables.leases_taken), tables.absorb_reads) == (taken, absorb_reads)
    assert len(tables.inserts[local_orgs.TABLE]) == 2


async def test_an_audit_row_the_server_never_answered_fails_no_write_of_the_org(
    tables: _Tables, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write's audit row is sent once the org's lease is free. The lease settles every
    insert sent under it, so an audit insert the server never answered, which `audit.emit`
    logs and drops, would fail a start, org.update or org.create whose row landed, and keep
    the org's lease to its TTL. Fails when the audit row is sent under the lease."""

    async def unanswered(event_type: str, **kw: Any) -> str:
        rmt_carry.note_send(f"audit-{len(tables.audited)}")  # no answer comes
        tables.audited.append((event_type, kw))
        return ""

    monkeypatch.setattr(audit, "emit", unanswered)
    assert await local_orgs.configure({"acme"}) == ["acme"]
    updated = await local_orgs.update("acme", 1, "root", display_name="Acme")
    made = await local_orgs.create(
        "beta", "Beta", "admin", "root", nonce="", claim_hash=b"\x01" * 32, claim_ttl_s=60
    )
    assert (updated["version"], made["version"]) == (2, 1)
    assert [e for e, _ in tables.audited] == ["org.create", "org.update", "org.create"]
    assert [settled for _, settled in tables.settled] == [True] * 3


async def test_a_start_gives_no_row_to_a_configured_org_an_absorb_not_landed_brings(
    tables: _Tables,
) -> None:
    """That absorb deleted the start's row once it claimed the org, so nothing here changes
    the org before its own row lands. Once the absorb is gone, the next start writes the
    row."""
    tables.absorbing["absorb:d2:acme"] = ["acme"]
    assert await local_orgs.configure({"acme", "beta"}) == ["beta"]
    assert [r["org"] for r in tables.inserts[local_orgs.TABLE]] == ["beta"]
    del tables.absorbing["absorb:d2:acme"]
    assert await local_orgs.configure({"acme", "beta"}) == ["acme"]


@pytest.mark.parametrize("by", ["a start", "the host's command"])
async def test_a_row_for_an_org_an_absorb_claims_once_it_began_is_not_written(
    tables: _Tables, monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    """An absorb claims acme after the start or the host's `loom org admin add` read acme's
    row and the absorbs, before it takes acme's lease. Each reads the absorbs again under
    the lease, which the absorb's pass takes to delete a start's row, so it writes no row
    the pass would then delete as its own copy: the start skips acme, the host's command
    refuses it. Fails when the absorbs are read only before the lease."""
    monkeypatch.setattr(local_orgs, "directory", lambda: _InUse("acme"))
    take = leases.take

    async def claimed_meanwhile(name: str, **kw: Any) -> Any:
        tables.absorbing["absorb:d2:acme"] = ["acme"]
        return await take(name, **kw)

    monkeypatch.setattr(leases, "take", claimed_meanwhile)
    if by == "a start":
        assert await local_orgs.configure({"acme"}) == []
    else:
        with pytest.raises(OrgExistsError, match="an absorb from deployment d2 brings it here"):
            await local_orgs.register("acme", "operator:ops")
    assert tables.inserts == {local_orgs.TABLE: [], org_admins.TABLE: []}
    assert tables.leases_taken == ["org-directory:acme"]


async def test_an_absorb_run_gives_a_configured_org_left_with_no_row_the_starts_row(
    tables: _Tables, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass deletes the start's row of each org it claims (`consolidate_ch.drop_started`).
    Once a pass or an abandon ends, each configured org, the orgs of the operator's entries
    included, that has no row and that no absorb begun here brings gets the row a start
    writes, and the run names them (`instance_absorb.give_rows_back`). A failed write leaves
    the run done and says what writes the rows; where the process does not gate orgs on its
    own directory it reads nothing."""
    from server.cli import instance_absorb as ia
    from server.core.errors import OverloadedError

    monkeypatch.setattr(cell, "_operator_orgs", None)  # the run hands in its reader
    monkeypatch.setattr(boot, "operator_orgs", lambda: {"code-org"})
    for name in ("oidc_jit_org", "code_org"):
        monkeypatch.setattr(settings, name, "")
    monkeypatch.setattr(settings, "self_signup_org", "dev")
    await local_orgs.configure({"dev"})
    tables.absorbing["absorb:d2:code-org"] = ["code-org"]
    lines: list[str] = []
    await ia.give_rows_back(lines.append)
    assert lines == [] and [r["org"] for r in tables.inserts[local_orgs.TABLE]] == ["dev"]
    del tables.absorbing["absorb:d2:code-org"]  # abandoned, or the source let it go
    await ia.give_rows_back(lines.append)
    assert lines == ["  gave code-org the directory row a start gives a configured org"]
    row = await local_orgs.get("code-org")
    assert (row["origin"], row["version"], row["owner_claim_sha256"]) == ("config", 1, None)
    assert tables.audited[-1][1]["org"] == "-"  # the deployment's, as a start's

    async def busy(orgs: Any) -> list[str]:
        raise OverloadedError("another change of org 'x' is running; retry", retry_after_s=1)

    monkeypatch.setattr(local_orgs, "configure", busy)
    await ia.give_rows_back(lines.append)
    # Some may have been written before the failure.
    assert lines[-1] == (
        "  writing the directory rows of configured orgs that have none failed (OVERLOADED: "
        "another change of org 'x' is running; retry): a server's next start or "
        "`loom org admin add` writes those still missing"
    )
    monkeypatch.setattr(local_orgs, "configure", lambda orgs: pytest.fail("configured"))
    monkeypatch.setattr(org_registry, "gates_locally", lambda: False)
    await ia.give_rows_back(lines.append)
    assert len(lines) == 2


async def test_org_create_of_a_configured_org_names_the_reissue_and_the_reissue_serves_it(
    tables: _Tables,
) -> None:
    await local_orgs.configure({"acme"})
    with pytest.raises(OrgExistsError, match="reissue_owner_claim"):
        await org_claims.create("acme", "acme", "admin", "root")
    row, claim = await org_claims.reissue("acme", 1, "root")
    assert (row["origin"], row["owner_claim_version"], row["version"]) == ("config", 1, 2)
    found = await local_orgs.claimable("acme")
    assert found is not None and found.bound_email(claim) == ""


async def test_the_boot_step_writes_the_configured_orgs_and_the_sign_up_org_only_where_it_gates(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    written: list[set[str]] = []

    async def _configure(orgs: Any) -> list[str]:
        written.append(set(orgs))
        return sorted(orgs)

    monkeypatch.setattr(local_orgs, "configure", _configure)
    monkeypatch.setattr(cell, "configured_orgs_here", lambda: {"code-org", "jit-org"})
    monkeypatch.setattr(cell, "_operator_orgs", None)
    monkeypatch.setattr(settings, "self_signup_org", "dev")
    monkeypatch.setattr(org_registry, "gates_locally", lambda: False)
    assert await boot.configure_org_directory() == []
    assert written == [] and cell._operator_orgs is None
    monkeypatch.setattr(org_registry, "gates_locally", lambda: True)
    with caplog.at_level(logging.INFO, logger="server.boot"):
        assert await boot.configure_org_directory() == ["code-org", "dev", "jit-org"]
    assert written == [{"code-org", "jit-org", "dev"}]
    # It hands in the operator orgs' reader itself, as an absorb's run calls it too.
    assert cell._operator_orgs is boot.operator_orgs
    # The boot log names the rows written, for the operator who issues their claims.
    assert "gave configured orgs a row in the org directory: code-org, dev, jit-org" in (
        caplog.text
    )
    # Before the process decides whether it runs the workers, and once the storage
    # authority is checked.
    calls = lifespan_calls()
    step = calls.index("boot.configure_org_directory")
    assert calls.index("boot.require_storage_authority") < step
    assert step < calls.index("_leader.decide_supervisor")


# -- loom org admin add ------------------------------------------------------------------


def _parsed(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    org_cli.register_org_cli(parser.add_subparsers())
    return parser.parse_args(["org", "admin", "add", *argv])


class _InUse:
    """The namespace directory's probe of the orgs that hold a row in a tenant table."""

    def __init__(self, *orgs: str) -> None:
        self.orgs = set(orgs)

    async def org_in_use(self, org: str) -> bool:
        return org in self.orgs


@pytest.fixture
def host(tables: _Tables, monkeypatch: pytest.MonkeyPatch) -> _Tables:
    """`loom org admin add` run on the host as `ops`: ann holds an account of acme, and
    `minted` holds rows written with minted tokens, but no directory row."""

    async def _holds(org: str, subject: str, **_: Any) -> bool:
        return (org, subject) == ("acme", "ann")

    monkeypatch.setattr(namespaces_repo, "holds_account", _holds)
    monkeypatch.setattr(local_orgs, "directory", lambda: _InUse("acme", "minted"))
    monkeypatch.setattr(cell, "_operator_orgs", None)  # the command hands in its reader
    monkeypatch.setattr(getpass, "getuser", lambda: "ops")
    monkeypatch.setattr(org_cli, "run_connected", lambda run, **_: asyncio.run(run(None)))
    return tables


def test_the_host_makes_an_account_its_orgs_admin_audited_in_the_org(
    host: _Tables, capsys: pytest.CaptureFixture[str]
) -> None:
    """acme is in use with no directory row: the command gives it one, so the admin it makes
    can make the next one with org.admin.add, which reads the org's row."""
    assert org_cli._cmd_admin_add(_parsed("--org", "acme", "--subject", "ann")) == 0
    out = capsys.readouterr().out
    assert "ann is now an org admin of acme (from their next sign-in)" in out
    assert asyncio.run(org_admins.is_admin("acme", "ann"))
    row = asyncio.run(org_admin_changes.org_here("acme"))
    assert (row["origin"], row["version"], row["owner_claim_sha256"]) == ("backfill", 1, None)
    assert host.audited == [
        (
            "org.create",
            {
                "org": "acme",
                "namespace": "-",
                "actor": "operator:ops",
                "subject": {"origin": "backfill"},
            },
        ),
        (
            "org_admin.granted",
            {
                "org": "acme",
                "namespace": "-",
                "actor": "operator:ops",
                "subject": {"subject": "ann", "changed": True},
            },
        ),
    ]
    # Again: nothing changes, and the answer says so.
    assert org_cli._cmd_admin_add(_parsed("--org", "acme", "--subject", "ann")) == 0
    assert capsys.readouterr().out == "ann already is an org admin of acme\n"
    assert len(host.inserts[org_admins.TABLE]) == 1
    assert len(host.inserts[local_orgs.TABLE]) == 1


def test_the_host_refuses_a_subject_with_no_account_in_the_org_and_writes_nothing(
    host: _Tables, capsys: pytest.CaptureFixture[str]
) -> None:
    """acme is in use with no directory row: the refusal leaves it none, and the org's
    admins read no operator action that made nobody an admin."""
    assert org_cli._cmd_admin_add(_parsed("--org", "acme", "--subject", "bob")) == 2
    assert "holds no account in org 'acme'" in capsys.readouterr().err
    assert host.inserts == {local_orgs.TABLE: [], org_admins.TABLE: []}
    assert host.audited == []


def _printed_claim(out: str, org: str) -> str:
    return out.split(f"owner claim of org {org}: ", 1)[1].split("\n", 1)[0]


def test_the_host_issues_an_owner_claim_for_a_configured_org(
    host: _Tables, capsys: pytest.CaptureFixture[str]
) -> None:
    asyncio.run(local_orgs.configure({"acme"}))
    assert org_cli._cmd_admin_add(_parsed("--org", "acme", "--claim")) == 0
    out = capsys.readouterr().out
    claim = _printed_claim(out, "acme")
    assert "Post it at https://loom.example/org/claim before " in out
    found = asyncio.run(local_orgs.claimable("acme"))
    assert found is not None and found.admits(claim)
    assert found.expires_at is not None and found.expires_at > datetime.now(UTC)
    # It opens the org whatever the org holds, as the host's `--subject` adds in any org; a
    # reissue through `org.update` opens none.
    assert found.opens_at is not None
    row = asyncio.run(local_orgs.get("acme"))
    reissue = (b"\x00" * 32, row["owner_claim_version"] + 1, 3600)
    asyncio.run(local_orgs.update("acme", row["version"], "admin", claim=reissue))
    again = asyncio.run(local_orgs.claimable("acme"))
    assert again is not None and again.opens_at is None
    reissued = host.audited[-2]
    assert reissued[0] == "org.update" and reissued[1]["actor"] == "operator:ops"
    assert reissued[1]["subject"]["reissued"] is True


def test_the_hosts_claim_is_random_so_a_shell_with_no_signing_secret_issues_none_guessable(
    host: _Tables, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A redeem compares only the claim's hash, so a claim derived under the development
    default, which a shell with no LOOM_JWT_SECRET holds, would redeem for anyone who
    derives it too."""
    monkeypatch.setattr(settings, "jwt_secret", DEV_JWT_SECRET)
    asyncio.run(local_orgs.configure({"acme"}))
    assert org_cli._cmd_admin_add(_parsed("--org", "acme", "--claim")) == 0
    claim = _printed_claim(capsys.readouterr().out, "acme")
    assert len(claim) == 64 and claim != org_admins.secret("acme", b"", 1)
    found = asyncio.run(local_orgs.claimable("acme"))
    assert found is not None and found.admits(claim)
    assert not found.admits(org_admins.secret("acme", b"", 1))


def test_the_hosts_claim_gives_an_org_in_use_or_configured_its_row_first(
    host: _Tables, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An org used only through minted tokens has no row, nor does a configured org before
    the first start of this build: the claim gives each its row, as an operator. A name in
    no use gets none."""
    monkeypatch.setattr(cell, "configured_orgs_here", lambda: {"jit-org"})
    for org in ("minted", "jit-org"):
        assert org_cli._cmd_admin_add(_parsed("--org", org, "--claim")) == 0
        found = asyncio.run(local_orgs.claimable(org))
        assert found is not None and found.admits(_printed_claim(capsys.readouterr().out, org))
    rows = {r["org"]: r for r in host.inserts[local_orgs.TABLE] if r["version"] == 1}
    assert (rows["minted"]["origin"], rows["jit-org"]["origin"]) == ("backfill", "config")
    created = [kw for e, kw in host.audited if e == "org.create"]
    assert [(kw["org"], kw["actor"]) for kw in created] == [
        ("minted", "operator:ops"),
        ("jit-org", "operator:ops"),
    ]
    assert org_cli._cmd_admin_add(_parsed("--org", "gone", "--claim")) == 2
    err = capsys.readouterr().err
    assert "'gone' has no row in the org directory and is not in use here" in err
    assert "org.create makes a new org" in err
    assert "gone" not in rows and len(host.inserts[local_orgs.TABLE]) == 4


def test_the_host_gives_no_row_to_an_org_an_absorb_not_landed_brings(
    host: _Tables, capsys: pytest.CaptureFixture[str]
) -> None:
    """acme has no row here, as none was written or the absorb deleted the one a start gave
    it once it claimed acme (`consolidate_ch.drop_started`; the integration case runs that
    one): both forms refuse, as org.create does, and write nothing."""
    host.absorbing["absorb:d2:acme"] = ["acme"]
    for how in (("--subject", "ann"), ("--claim",)):
        assert org_cli._cmd_admin_add(_parsed("--org", "acme", *how)) == 2
        assert capsys.readouterr().err == (
            "loom org admin add: org 'acme' exists: an absorb from deployment d2 brings it "
            "here and has not landed\n"
        )
    assert host.inserts == {local_orgs.TABLE: [], org_admins.TABLE: []}


def test_an_org_only_the_operators_entries_name_counts_as_configured_on_the_host(
    host: _Tables, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before the first start of this build, an org named only by the operator's code or
    tracker entries has no row and may hold none of its own: the command reads those entries
    as a start does, so the org gets the `config` row a start would write."""
    monkeypatch.setattr(boot, "operator_orgs", lambda: {"code-org"})
    assert org_cli._cmd_admin_add(_parsed("--org", "code-org", "--claim")) == 0
    claim = _printed_claim(capsys.readouterr().out, "code-org")
    found = asyncio.run(local_orgs.claimable("code-org"))
    assert found is not None and found.admits(claim) and found.origin == "config"


def test_the_hosts_claim_says_where_to_post_it_with_no_public_url(
    host: _Tables, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(settings, "public_base_url", "")
    asyncio.run(local_orgs.configure({"acme"}))
    assert org_cli._cmd_admin_add(_parsed("--org", "acme", "--claim")) == 0
    out = capsys.readouterr().out
    assert (
        "Post it at /org/claim on the server's public URL (LOOM_PUBLIC_BASE_URL is not set "
        "in this shell) before "
    ) in out


def _no_connect(*_a: Any, **_k: Any) -> Any:
    raise AssertionError("a refused command connects to nothing")


class _NoKeys:
    """A ClickHouse with no keyring rows, for the mint the refusal names."""

    async def query_all(self, sql: str, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return []


@pytest.mark.usefixtures("stub_model_command")
@pytest.mark.parametrize("argv", [("--subject", "ann"), ("--claim",)])
def test_postgres_with_no_router_refuses_and_names_a_mint_that_makes_the_org_admin(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    argv: tuple[str, ...],
) -> None:
    """Fails when the refusal names a platform admin as that mode's org-wide authority
    (platform_admin counts at no tenant check), or names a mint command that does not run
    there and give the subject an org_admin token of the org, audited in the org."""
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(org_cli, "run_connected", _no_connect)
    assert org_cli._cmd_admin_add(_parsed("--org", "acme", *argv)) == 2
    err = capsys.readouterr().err
    assert "platform admin" not in err
    [printed] = re.findall(r"`(loom mint-token [^`]*)`", err)

    audited: list[tuple[str, dict[str, Any]]] = []

    async def emit(event: str, **kw: Any) -> str:
        audited.append((event, kw))
        return "row-hash"

    # The mint runs offline with no Postgres to read; the mode it mints for is `kept()`.
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(org_admins, "kept", lambda: False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(settings, "jwt_secret", "s" * 40)
    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(
        access, "run_connected", lambda run, **_declared: asyncio.run(run(_NoKeys()))
    )
    mint = shlex.split(printed.replace("<org>", "acme").replace("<subject>", "ann"))
    assert cli.main(mint[1:]) == 0
    claims = pyjwt.decode(capsys.readouterr().out.strip(), options={"verify_signature": False})
    assert (claims["org"], claims["sub"], claims["roles"]) == ("acme", "ann", ["org_admin"])
    [(event, kw)] = audited
    assert (event, kw["org"], kw["subject"]["subject"]) == ("auth.org_admin_minted", "acme", "ann")


def test_a_cell_refuses_a_claim_it_could_not_write(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(org_cli, "run_connected", _no_connect)
    assert org_cli._cmd_admin_add(_parsed("--org", "acme", "--claim")) == 2
    assert "pass --subject" in capsys.readouterr().err


def test_the_command_takes_a_subject_or_a_claim_never_both_nor_neither() -> None:
    assert _parsed("--org", "acme", "--claim").claim
    assert _parsed("--org", "acme", "--subject", "ann").subject == "ann"
    for argv in (("--org", "acme"), ("--org", "acme", "--claim", "--subject", "ann")):
        with pytest.raises(SystemExit):
            _parsed(*argv)
