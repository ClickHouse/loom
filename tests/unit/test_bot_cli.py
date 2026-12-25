"""`loom bot create --generate-key`: a refused bot leaves no key behind, and a
failure that may have come after the save keeps the key the bot stands on. Its flags are
set only once every replica enforces them, a replace names each flag it would drop, and
the command says what a replace cut off."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth.grant_claims import NotClaimed
from server.cli import bots
from server.core.errors import BackendUnavailableError, GrantBusyError
from server.identity.app import account_admin


def _args(key: Path) -> argparse.Namespace:
    return argparse.Namespace(
        name="triage",
        org="acme",
        namespace_role=["triage=writer"],
        generate_key=str(key),
        public_key=None,
        issuer="",
        audience="",
        claim=[],
        jwks_uri="",
        max_token_age=3600,
        max_agents=1000,
        max_access_token_ttl=3600,
        agent_claim="",
        platform_admin=False,
        read_only=False,
        grants_only=None,
        acting_for="attribution",
        require_audience=False,
        delegation="",
        redirect_uri=[],
        reads_as=[],
        audience_groups=[],
        dry_run=False,
        companion_writer="",
        declares_derivation=False,
        isolates_contexts=False,
        public_client=False,
        client_id_url="",
        replace=False,
        clear_flags=False,
    )


@pytest.fixture(autouse=True)
def _offline(monkeypatch) -> None:
    monkeypatch.setattr(bots, "run_connected", lambda run, **_declared: asyncio.run(run(None)))


@pytest.fixture
def enforced(monkeypatch) -> None:
    from server.auth import bot_flags

    async def state() -> str:
        return "enforced"

    monkeypatch.setattr(bot_flags, "state", state)


class _Saved:
    """The bot rows `create_bot` reads and writes, a row without `active` read as active,
    and the subjects whose tokens it ended."""

    def __init__(self) -> None:
        self.bots: dict[str, Any] = {}
        self.writes: list[Any] = []
        self.ended: list[tuple[str, str]] = []

    async def get(self, name: str, *, active_only: bool = True) -> Any:
        row = self.bots.get(name)
        return None if row is None or (active_only and not row.get("active", True)) else row

    async def save(
        self, m: Any, *, by: str, active: bool = True, replaces: str | None = None
    ) -> None:
        self.writes.append(m)
        self.bots[m["name"]] = dict(m)

    async def cut_off(self, subject: str, *, reason: str, **_: Any) -> None:
        self.ended.append((subject, reason))


@pytest.fixture
def saved(monkeypatch) -> _Saved:
    """`_Saved`, with every namespace active and no revocation, wait or consent left in
    the way."""
    from server.auth import consent, machines, revocation
    from server.identity.store import namespaces

    fake = _Saved()
    monkeypatch.setattr(machines, "get", fake.get)
    monkeypatch.setattr(machines, "save", fake.save)
    monkeypatch.setattr(namespaces, "is_active", AsyncMock(return_value=True))
    monkeypatch.setattr(revocation, "revoked_outright", AsyncMock(return_value=False))
    monkeypatch.setattr(revocation, "cut_off", fake.cut_off)
    monkeypatch.setattr(revocation, "wait_out", AsyncMock(return_value=None))
    monkeypatch.setattr(consent, "unended", AsyncMock(return_value=[]))
    monkeypatch.setattr(account_admin.audit, "emit", AsyncMock(return_value=""))
    return fake


@pytest.mark.parametrize(
    ("error", "raised"),
    [
        (ValueError("bot exists"), None),
        (GrantBusyError("a namespace is changing"), None),  # its claim not had
        (NotClaimed("a namespace is changing", operation="grant_change"), None),
        (BackendUnavailableError("timeout", operation="grant_change"), BackendUnavailableError),
        (RuntimeError("CH away"), RuntimeError),
    ],
)
def test_the_key_goes_with_a_bot_never_saved(
    monkeypatch, tmp_path, error: Exception, raised: type[Exception] | None
) -> None:
    """`create_bot` raises an unfinished save for anything once its save began, so anything
    else came before it: the bot is not saved and its generated key is worth nothing."""

    async def create_bot(bot: Any, *, by: str, replace: bool, clear_flags: bool) -> None:
        raise error

    monkeypatch.setattr(account_admin, "create_bot", create_bot)
    key = tmp_path / "bot.pem"
    if raised:
        with pytest.raises(raised):
            bots._cmd_create(_args(key))
    else:
        assert bots._cmd_create(_args(key)) == 2
    assert not key.exists()


def test_the_key_stays_with_a_bot_that_may_be_saved(monkeypatch, tmp_path, capsys) -> None:
    """Exit 3, apart from a refusal's 2: the key file stays, and the run that finishes the
    create is named. A fresh bot had no tokens to cut off."""

    async def create_bot(bot: Any, *, by: str, replace: bool, clear_flags: bool) -> None:
        raise account_admin.SaveUnfinished(
            "triage", RuntimeError("Keeper away after the save"), tokens_left=False
        )

    monkeypatch.setattr(account_admin, "create_bot", create_bot)
    key = tmp_path / "bot.pem"
    assert bots._cmd_create(_args(key)) == 3
    assert key.exists()
    said = capsys.readouterr().err
    assert "may be saved" in said and str(key) in said and "old tokens" not in said
    assert "--replace and another --generate-key path" in said


def test_a_replace_whose_cutoff_waits_on_another_revocation_keeps_its_key(
    monkeypatch, tmp_path, capsys
) -> None:
    """The cutoff a replace takes after its save can find another revocation of the bot's
    subject running (`GRANT_BUSY`): the bot stands on the new key by then, so its file
    stays, and the run the message names finishes the replace."""
    from unittest.mock import AsyncMock

    from server.auth import machines, revocation
    from server.identity.store import namespaces

    saved: dict[str, Any] = {"triage": {"name": "triage", "org": "acme", "ns_roles": []}}

    async def get(name: str, *, active_only: bool = True) -> Any:
        return saved.get(name)

    async def save(
        m: machines.Machine, *, by: str, active: bool = True, replaces: str | None = None
    ) -> None:
        saved[m["name"]] = dict(m)

    async def busy(subject: str, **kw: Any) -> None:
        raise GrantBusyError("another revocation of this subject is running; retry shortly")

    monkeypatch.setattr(machines, "get", get)
    monkeypatch.setattr(machines, "save", save)
    monkeypatch.setattr(namespaces, "is_active", AsyncMock(return_value=True))
    monkeypatch.setattr(revocation, "revoked_outright", AsyncMock(return_value=False))
    monkeypatch.setattr(revocation, "cut_off", busy)
    monkeypatch.setattr(account_admin.audit, "emit", AsyncMock(return_value=""))
    key = tmp_path / "bot.pem"
    args = _args(key)
    args.replace = True
    assert bots._cmd_create(args) == 3
    assert key.exists() and saved["triage"]["public_keys"]
    said = capsys.readouterr().err
    assert "its old tokens not yet cut off" in said
    assert "run this again with --replace and another --generate-key path" in said
    # As it says: the kept file is not written over, so the run takes another path.
    monkeypatch.setattr(revocation, "cut_off", AsyncMock(return_value=None))
    monkeypatch.setattr(revocation, "wait_out", AsyncMock(return_value=None))
    first = saved["triage"]["public_keys"]
    args.generate_key = str(tmp_path / "again.pem")
    assert bots._cmd_create(args) == 0
    assert (tmp_path / "again.pem").exists() and saved["triage"]["public_keys"] != first


def test_a_bots_longest_token_is_given_on_the_command_line(monkeypatch, tmp_path) -> None:
    saved: list[Any] = []

    async def create_bot(bot: Any, *, by: str, replace: bool, clear_flags: bool) -> None:
        saved.append(bot)

    monkeypatch.setattr(account_admin, "create_bot", create_bot)
    args = _args(tmp_path / "bot.pem")
    args.max_access_token_ttl = 86400
    assert bots._cmd_create(args) == 0
    assert saved[0]["max_access_token_s"] == 86400
    args = _args(tmp_path / "other.pem")
    args.max_access_token_ttl = 86401
    assert bots._cmd_create(args) == 2 and len(saved) == 1


def test_bot_list_shows_a_shorter_maximum_apart_from_the_proofs(monkeypatch, capsys) -> None:
    from server.auth import machines

    row = {"has_key": 1, "issuer": "", "agent_claim": "", "active": 1, "org": "acme"}
    row |= {"ns_roles": [("triage", "writer")], "platform_admin": 0}

    async def listed() -> list[dict[str, Any]]:
        return [
            row | {"name": "hourly", "max_access_token_s": 3600},
            row | {"name": "brief", "max_access_token_s": 600},
        ]

    monkeypatch.setattr(machines, "listed", listed)
    assert bots._cmd_list(argparse.Namespace()) == 0
    hourly, brief = capsys.readouterr().out.splitlines()
    assert hourly.endswith(" key") and "max access token" not in hourly
    assert brief.endswith(" key  max access token 600 s")


def test_bot_list_words_a_bots_flags_after_its_proofs(monkeypatch, capsys) -> None:
    from server.auth import machines

    row = {"has_key": 1, "issuer": "", "agent_claim": "", "active": 1, "org": "acme"}
    row |= {"ns_roles": [("triage", "writer")], "platform_admin": 0, "max_access_token_s": 3600}

    async def listed() -> list[dict[str, Any]]:
        return [row | {"name": "plain"}, row | {"name": "granter", "grants_only": 1}]

    monkeypatch.setattr(machines, "listed", listed)
    assert bots._cmd_list(argparse.Namespace()) == 0
    plain, granter = capsys.readouterr().out.splitlines()
    assert plain.endswith(" key")
    assert granter.endswith(" key  grants only (max viewer)")


def test_bot_list_names_a_bots_identity_labels_after_its_flags(monkeypatch, capsys) -> None:
    from server.auth import machines

    row = {"has_key": 1, "issuer": "", "agent_claim": "", "active": 1, "org": "acme"}
    row |= {"ns_roles": [("triage", "viewer")], "platform_admin": 0, "max_access_token_s": 3600}

    async def listed() -> list[dict[str, Any]]:
        return [row | {"name": "desk", "read_only": 1, "reads_as": ["support-desk", "billing"]}]

    monkeypatch.setattr(machines, "listed", listed)
    assert bots._cmd_list(argparse.Namespace()) == 0
    assert (
        capsys.readouterr().out.rstrip().endswith(" key  read-only  labels: support-desk, billing")
    )


def test_bot_list_shows_a_bots_audience_groups(monkeypatch, capsys) -> None:
    from server.auth import machines

    row = {"has_key": 1, "issuer": "", "agent_claim": "", "active": 1, "org": "acme"}
    row |= {"ns_roles": [("triage", "writer")], "platform_admin": 0, "max_access_token_s": 3600}

    async def listed() -> list[dict[str, Any]]:
        return [row | {"name": "chat", "audience_groups": ["group:eng", "group:ops"]}]

    monkeypatch.setattr(machines, "listed", listed)
    assert bots._cmd_list(argparse.Namespace()) == 0
    assert capsys.readouterr().out.rstrip().endswith(" key  audience groups: group:eng, group:ops")


def test_the_cli_takes_the_flags_as_the_admin_route_does() -> None:
    parser = argparse.ArgumentParser()
    bots.register_bot_cli(parser.add_subparsers())
    base = ["bot", "create", "--name", "triage", "--org", "acme"]
    args = parser.parse_args([*base, "--grants-only"])
    assert (args.grants_only, args.read_only, args.acting_for) == ("viewer", False, "attribution")
    args = parser.parse_args([*base, "--grants-only", "writer", "--acting-for", "strict"])
    assert (args.grants_only, args.acting_for) == ("writer", "strict")
    assert parser.parse_args(base).grants_only is None
    groups = ["--audience-groups", "group:eng", "--audience-groups", "group:ops"]
    assert parser.parse_args([*base, *groups]).audience_groups == ["group:eng", "group:ops"]
    assert parser.parse_args(base).audience_groups == []


@pytest.mark.usefixtures("enforced")
def test_a_bot_is_saved_with_its_audience_groups(saved, tmp_path, capsys) -> None:
    args = _args(tmp_path / "bot.pem")
    args.audience_groups = ["group:eng", "group:ops"]
    assert bots._cmd_create(args) == 0
    [row] = saved.writes
    assert row["audience_groups"] == ["group:eng", "group:ops"]
    assert "  audience groups: group:eng, group:ops" in capsys.readouterr().out.splitlines()
    args = _args(tmp_path / "other.pem")
    args.audience_groups = ["eng"]
    assert bots._cmd_create(args) == 2
    assert "an audience group is group:<id>" in capsys.readouterr().err


@pytest.mark.usefixtures("enforced")
@pytest.mark.parametrize("most", ["viewer", "writer"])
def test_a_grants_only_bot_is_saved_with_its_label(saved, tmp_path, capsys, most: str) -> None:
    args = _args(tmp_path / "bot.pem")
    args.grants_only = most
    assert bots._cmd_create(args) == 0
    [row] = saved.writes
    assert (row["grants_only"], row["grants_only_max_role"]) == (
        True,
        "" if most == "viewer" else most,
    )
    out = capsys.readouterr().out
    assert f"  flags: grants only (max {most})" in out.splitlines()
    assert "earlier tokens" not in out and saved.ended == []


@pytest.mark.usefixtures("enforced")
def test_a_bot_is_read_only_or_grants_only_not_both(saved, tmp_path, capsys) -> None:
    args = _args(tmp_path / "bot.pem")
    args.read_only, args.grants_only = True, "viewer"
    assert bots._cmd_create(args) == 2
    assert saved.writes == [] and not (tmp_path / "bot.pem").exists()
    assert "read-only or grants-only, not both" in capsys.readouterr().err


def test_a_flag_waits_for_every_replica(monkeypatch, saved, tmp_path, capsys) -> None:
    """Fails when a flag is set while a replica that cannot enforce it serves."""
    from server.auth import bot_flags

    async def state() -> str:
        return "pending"

    monkeypatch.setattr(bot_flags, "state", state)
    args = _args(tmp_path / "bot.pem")
    args.read_only = True
    assert bots._cmd_create(args) == 2
    assert saved.writes == [] and not (tmp_path / "bot.pem").exists()
    said = capsys.readouterr().err
    assert f"migration {bot_flags.BOT_FLAGS_MIGRATION} or later" in said
    assert "bot_flags: pending" in said
    # An unflagged bot does not wait.
    assert bots._cmd_create(_args(tmp_path / "plain.pem")) == 0 and len(saved.writes) == 1


@pytest.mark.usefixtures("enforced")
@pytest.mark.parametrize("fleet", [False, True])
def test_a_bot_that_requires_an_audience_waits_for_its_own_migration(
    monkeypatch, saved, tmp_path, capsys, fleet: bool
) -> None:
    """Fails when `--require-audience` is saved while a replica that cannot refuse the
    bot's reads without an audience serves, though every replica enforces the other flags,
    or when it is saved without its label once they all can."""
    from server.auth import bot_flags, machines

    asked: list[int] = []

    async def fleet_at(_ch: Any, migration: int) -> bool:
        asked.append(migration)
        return fleet

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    args = _args(tmp_path / "bot.pem")
    args.require_audience = True
    assert bots._cmd_create(args) == (0 if fleet else 2)
    assert asked == [bot_flags.REQUIRE_AUDIENCE_MIGRATION]
    if not fleet:
        assert saved.writes == [] and not (tmp_path / "bot.pem").exists()
        assert (
            f"migration {bot_flags.REQUIRE_AUDIENCE_MIGRATION} or later" in capsys.readouterr().err
        )
        return
    [row] = saved.writes
    assert row["require_audience"] is True
    assert "  flags: requires an audience" in capsys.readouterr().out.splitlines()


@pytest.mark.usefixtures("enforced")
def test_a_replace_that_would_drop_a_flag_saves_nothing(saved, tmp_path, capsys) -> None:
    """Fails when a replace, a key rotation included, drops a flag the bot carries
    without the operator saying so, or names the flag in other words than it takes."""
    args = _args(tmp_path / "bot.pem")
    args.grants_only = "viewer"
    assert bots._cmd_create(args) == 0
    capsys.readouterr()
    args = _args(tmp_path / "again.pem")
    args.replace = True
    assert bots._cmd_create(args) == 2
    assert len(saved.writes) == 1 and saved.ended == [] and not (tmp_path / "again.pem").exists()
    assert capsys.readouterr().err.strip() == (
        "✗ replacing bot 'triage' would drop --grants-only viewer; pass them again, or "
        "clear_flags (--clear-flags) to drop them"
    )
    args.clear_flags = True
    assert bots._cmd_create(args) == 0
    assert saved.bots["triage"]["grants_only"] is False
    assert saved.ended == [("sa:triage", "bot replaced")]
    out = capsys.readouterr().out.splitlines()
    assert "  earlier tokens of sa:triage ended" in out
    assert not any(line.startswith("  flags:") for line in out)


@pytest.mark.usefixtures("enforced")
def test_a_replace_of_a_name_no_bot_holds_ends_no_tokens(saved, tmp_path, capsys) -> None:
    args = _args(tmp_path / "bot.pem")
    args.replace = True
    assert bots._cmd_create(args) == 0
    assert saved.ended == [] and "earlier tokens" not in capsys.readouterr().out


@pytest.mark.usefixtures("enforced")
def test_a_replaced_delegating_bot_is_told_it_exchanges_again(saved, tmp_path, capsys) -> None:
    saved.bots["triage"] = {
        "name": "triage",
        "org": "acme",
        "ns_roles": [],
        "delegation": "consented",
    }
    args = _args(tmp_path / "bot.pem")
    args.replace = args.clear_flags = True
    assert bots._cmd_create(args) == 0
    assert (
        "  earlier tokens of sa:triage ended, its delegation tokens included; it exchanges "
        "each person's grant again"
    ) in capsys.readouterr().out.splitlines()


@pytest.mark.usefixtures("enforced")
@pytest.mark.parametrize("trusted", [True, False])
def test_a_strict_bot_is_told_when_it_acts_for_nobody(
    monkeypatch, saved, tmp_path, capsys, trusted: bool
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "trusted_callers", "sa:triage" if trusted else "sa:other")
    args = _args(tmp_path / "bot.pem")
    args.acting_for = "strict"
    assert bots._cmd_create(args) == 0
    out = capsys.readouterr().out.splitlines()
    assert "  flags: strict acting-for" in out
    warning = "  ! acting_for strict: add sa:triage to trusted_callers for it to act for people"
    assert (warning in out) is not trusted


_CALLBACK = "https://helpdesk.example.com/loom/callback"


def _consented(key: Path) -> argparse.Namespace:
    args = _args(key)
    args.delegation, args.redirect_uri = "consented", [_CALLBACK]
    return args


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"redirect_uri": []}, "at least one redirect URI"),
        ({"generate_key": None}, "needs a key"),
        ({"redirect_uri": ["http://helpdesk.example.com/cb"]}, "a redirect URI is https"),
        ({"redirect_uri": [f"{_CALLBACK}#frag"]}, "no fragment"),
        ({"redirect_uri": ["https://user@helpdesk.example.com/cb"]}, "no user name"),
        ({"redirect_uri": ["https://helpdesk.example.com/a b"]}, "no white space"),
        ({"redirect_uri": [f"{_CALLBACK}?{'a' * 512}"]}, "at most 512 characters"),
        ({"delegation": ""}, "give it with delegation consented"),
        ({"platform_admin": True, "namespace_role": []}, "cannot read as a person"),
    ],
)
def test_a_delegating_bot_is_refused_without_what_it_needs(
    monkeypatch, tmp_path, capsys, change: dict[str, Any], said: str
) -> None:
    create = AsyncMock()
    monkeypatch.setattr(account_admin, "create_bot", create)
    key = tmp_path / "bot.pem"
    args = _consented(key)
    for name, value in change.items():
        setattr(args, name, value)
    if args.generate_key is None:
        args.issuer, args.audience, args.claim = "https://ci.example.com", "loom", ["repo=acme/x"]
    assert bots._cmd_create(args) == 2
    assert said in capsys.readouterr().err and not create.await_count and not key.exists()


def test_a_delegating_bot_is_saved_with_its_redirect_uris(monkeypatch, tmp_path, capsys) -> None:
    saved: list[Any] = []

    async def create_bot(bot: Any, *, by: str, replace: bool, clear_flags: bool) -> None:
        saved.append(bot)

    monkeypatch.setattr(account_admin, "create_bot", create_bot)
    args = _consented(tmp_path / "bot.pem")
    args.redirect_uri = [_CALLBACK, _CALLBACK]
    assert bots._cmd_create(args) == 0
    assert saved[0]["delegation"] == "consented" and saved[0]["redirect_uris"] == [_CALLBACK]
    assert f"delegation: consented, back to {_CALLBACK}" in capsys.readouterr().out


def test_a_bot_is_saved_with_the_labels_it_reads_as(monkeypatch, tmp_path, capsys) -> None:
    saved: list[Any] = []

    async def create_bot(bot: Any, *, by: str, replace: bool, clear_flags: bool) -> None:
        saved.append(bot)

    monkeypatch.setattr(account_admin, "create_bot", create_bot)
    args = _args(tmp_path / "bot.pem")
    args.reads_as = ["support-desk", "billing"]
    assert bots._cmd_create(args) == 0
    assert saved[0]["reads_as"] == ["support-desk", "billing"]
    assert "labels: support-desk, billing" in capsys.readouterr().out
    args = _args(tmp_path / "again.pem")
    args.reads_as = ["Support"]
    assert bots._cmd_create(args) == 2
    assert "reads_as: lower-case letters" in capsys.readouterr().err


def test_a_dry_run_prints_what_the_labels_read_as_and_saves_nothing(
    monkeypatch, tmp_path, capsys
) -> None:
    from server.knowledge.app import source_reads_as

    asked: list[tuple[str, list[str], dict[str, Any]]] = []

    async def preview(org: str, labels: list[str], **cut: Any) -> tuple[list[Any], bool]:
        asked.append((org, list(labels), cut))
        desk = {
            "namespace": "support",
            "name": "desk",
            "targets": [
                {"target": "group:support-team", "items": 12},
                {"target": "group:escalations", "items": 1},
                {"target": "user:lee@acme.example.com", "items": 0, "refused": "reads_as_person"},
                {"target": "user:desk@acme.example.com", "items": 0, "refused": "unchecked"},
            ],
        }
        wide = {
            "namespace": "archive",
            "name": "drive",
            "targets": [{"target": "group:support-team", "items": None}],
        }
        rows = [
            {"label": "support-desk", "sources": [desk, wide]},
            {"label": "billing", "sources": []},
        ]
        return rows, False

    monkeypatch.setattr(source_reads_as, "preview", preview)
    monkeypatch.setattr(account_admin, "create_bot", AsyncMock(side_effect=AssertionError))
    key = tmp_path / "bot.pem"
    args = _args(key)
    args.reads_as, args.dry_run = ["support-desk", "billing"], True
    assert bots._cmd_create(args) == 0
    # The host's operator reads every source: nothing is cut.
    assert asked == [
        ("acme", ["support-desk", "billing"], {"hidden": [], "scope": "", "scope_params": {}})
    ]
    assert not key.exists()
    out = capsys.readouterr().out
    assert "  support-desk:\n    support/desk\n      group:support-team  12 items\n" in out
    assert "      group:escalations  1 item\n" in out
    assert "user:lee@acme.example.com  a person: admits nothing" in out
    assert "user:desk@acme.example.com  not checked: admits nothing until its lookup answers" in out
    assert (
        "    archive/drive\n      group:support-team  not counted: past what one dry run reads\n"
    ) in out
    assert "  billing: mapped on no source" in out
    assert "more sources map these labels than this lists" in out
    args.reads_as = []
    assert bots._cmd_create(args) == 2
    assert "name at least one" in capsys.readouterr().err
    args.reads_as = ["Support"]
    assert bots._cmd_create(args) == 2 and len(asked) == 1


def test_a_replace_of_a_delegating_bot_names_what_it_must_send_again(
    saved, tmp_path, capsys
) -> None:
    """Fails when a key rotation that leaves out --delegation turns delegation off."""
    held: dict[str, Any] = {"name": "triage", "org": "acme", "ns_roles": [("triage", "writer")]}
    held |= {"delegation": "consented", "redirect_uris": [_CALLBACK], "public_keys": "k"}
    saved.bots["triage"] = held | {"active": True}
    args = _args(tmp_path / "bot.pem")
    args.replace = True
    assert bots._cmd_create(args) == 2
    said = capsys.readouterr().err
    assert f"would drop --delegation consented, --redirect-uri {_CALLBACK};" in said
    assert "this release cannot set it" not in said and "cannot set" not in said
    assert saved.writes == [] and not (tmp_path / "bot.pem").exists()
    again = _consented(tmp_path / "again.pem")
    again.replace = True
    again.redirect_uri = ["https://helpdesk.example.com/other"]  # a changed list drops nothing
    assert bots._cmd_create(again) == 0
    assert saved.writes[0]["delegation"] == "consented"
    assert saved.writes[0]["redirect_uris"] == ["https://helpdesk.example.com/other"]


def test_a_disabled_delegating_bot_is_created_again_without_delegation(
    saved, tmp_path, capsys
) -> None:
    """Fails when a disabled bot that read as people cannot be created again without
    delegation, or drops it unasked: --clear-flags drops it, as it drops any flag."""
    held: dict[str, Any] = {"name": "triage", "org": "acme", "ns_roles": [("triage", "writer")]}
    held |= {"delegation": "consented", "redirect_uris": [_CALLBACK], "public_keys": "k"}
    saved.bots["triage"] = held | {"active": False}
    args = _args(tmp_path / "bot.pem")
    assert bots._cmd_create(args) == 2
    assert "would drop --delegation consented" in capsys.readouterr().err
    assert saved.writes == []
    args.clear_flags = True
    assert bots._cmd_create(args) == 0
    assert (saved.writes[0]["delegation"], saved.writes[0]["redirect_uris"]) == ("", [])


def test_bot_list_says_a_bot_reads_as_consenting_people(monkeypatch, capsys) -> None:
    from server.auth import machines

    row = {"has_key": 1, "issuer": "", "agent_claim": "", "active": 1, "org": "acme"}
    row |= {"ns_roles": [("triage", "writer")], "platform_admin": 0, "max_access_token_s": 3600}

    async def listed() -> list[dict[str, Any]]:
        return [row | {"name": "helpdesk", "delegation": "consented"}]

    monkeypatch.setattr(machines, "listed", listed)
    assert bots._cmd_list(argparse.Namespace()) == 0
    assert capsys.readouterr().out.rstrip().endswith(" key  reads as consenting people")


@pytest.mark.usefixtures("enforced")
def test_a_bot_that_keeps_contexts_apart_is_told_what_it_costs(
    monkeypatch, saved, tmp_path, capsys
) -> None:
    from server.auth import machines

    async def at(client: Any, migration: int) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at", at)
    args = _args(tmp_path / "bot.pem")
    args.isolates_contexts = True
    assert bots._cmd_create(args) == 0
    [row] = saved.writes
    assert row["isolates_contexts"] is True
    out = capsys.readouterr().out.splitlines()
    assert "  flags: keeps contexts apart" in out
    assert f"  ! isolates_contexts: {bots.ISOLATES_CONTEXTS_COST}" in out


def test_the_cli_takes_the_context_flag() -> None:
    parser = argparse.ArgumentParser()
    bots.register_bot_cli(parser.add_subparsers())
    base = ["bot", "create", "--name", "triage", "--org", "acme"]
    assert parser.parse_args([*base, "--isolates-contexts"]).isolates_contexts is True
    assert parser.parse_args(base).isolates_contexts is False


_CLIENT_URL = "https://notes.example.com/oauth/client.json"


def _public(key: Path) -> argparse.Namespace:
    args = _args(key)
    args.generate_key, args.public_client, args.client_id_url = None, True, _CLIENT_URL
    return args


def test_the_cli_takes_a_public_client_by_its_client_id_url() -> None:
    parser = argparse.ArgumentParser()
    bots.register_bot_cli(parser.add_subparsers())
    base = ["bot", "create", "--name", "notes", "--org", "acme"]
    args = parser.parse_args([*base, "--public-client", "--client-id-url", _CLIENT_URL])
    assert (args.public_client, args.client_id_url) == (True, _CLIENT_URL)
    assert (parser.parse_args(base).public_client, parser.parse_args(base).client_id_url) == (
        False,
        "",
    )


def test_a_public_client_is_saved_with_its_client_id_url_and_no_key(
    monkeypatch, tmp_path, capsys
) -> None:
    from server.auth import client_metadata

    saved: list[Any] = []

    async def create_bot(bot: Any, *, by: str, replace: bool, clear_flags: bool) -> None:
        saved.append(bot)

    monkeypatch.setattr(account_admin, "create_bot", create_bot)
    assert bots._cmd_create(_public(tmp_path / "bot.pem")) == 0
    [bot] = saved
    assert (bot["public_client"], bot["client_id_url"], bot["public_keys"]) == (
        True,
        _CLIENT_URL,
        "",
    )
    assert capsys.readouterr().out.splitlines()[0] == (
        f"bot triage: client_id {_CLIENT_URL} in acme; "
        "its tokens read as each person who approves it"
    )

    async def refused(bot: Any, **_: Any) -> None:
        raise client_metadata.ClientMetadataRefused(
            "host_not_allowlisted", "notes.example.com is not in outbound_hosts_allowlist"
        )

    monkeypatch.setattr(account_admin, "create_bot", refused)
    assert bots._cmd_create(_public(tmp_path / "bot.pem")) == 2
    assert "is not in outbound_hosts_allowlist" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"public_client": False}, "a client ID URL names a public client"),
        ({"client_id_url": ""}, "needs the https URL of its metadata document"),
        ({"client_id_url": "http://notes.example.com/c.json"}, "a client ID URL is https"),
        ({"generate_key": "key"}, "a public client holds no key and no trust"),
    ],
)
def test_a_public_client_is_refused_without_what_it_needs(
    monkeypatch, tmp_path, capsys, change: dict[str, Any], said: str
) -> None:
    create = AsyncMock()
    monkeypatch.setattr(account_admin, "create_bot", create)
    args = _public(tmp_path / "bot.pem")
    for name, value in change.items():
        setattr(args, name, str(tmp_path / "bot.pem") if value == "key" else value)
    assert bots._cmd_create(args) == 2
    assert said in capsys.readouterr().err and not create.await_count
    assert not (tmp_path / "bot.pem").exists()


def test_bot_list_names_a_public_clients_url(monkeypatch, capsys) -> None:
    from server.auth import machines

    row = {"has_key": 0, "issuer": "", "agent_claim": "", "active": 1, "org": "acme"}
    row |= {"ns_roles": [("notes", "writer")], "platform_admin": 0, "max_access_token_s": 3600}

    async def listed() -> list[dict[str, Any]]:
        return [row | {"name": "notes", "public_client": 1, "client_id_url": _CLIENT_URL}]

    monkeypatch.setattr(machines, "listed", listed)
    assert bots._cmd_list(argparse.Namespace()) == 0
    out = capsys.readouterr().out.rstrip()
    assert out.endswith(f" client {_CLIENT_URL}  public client: reads as the people who approve it")
