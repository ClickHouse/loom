"""`loom compliance export` and the `loom compliance` family: the window the dates name,
the org the session holds, the plan printed before any download, `--check` writing
nothing, the file written whole or not at all and never through a file or link left at
its name, refusals, an unreachable server, a file that cannot be written and an answer
without a field the command sent exiting 1, and the SDK's and the server's `compliance`
parsers building side by side, with the server's `verify-chain` alone run with the
checkout's .env."""

from __future__ import annotations

import argparse
import base64
import errno
import io
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import Agent, compliance
from loom import cli as sdk_cli
from loom.cli_compliance import window_of

from server.cli import app
from server.insights.domain.compliance import MANIFEST_SENTENCES
from tests.unit.cli_notes import NOTED, NOTES, sdk_answers

SERVER = "https://loom.example"
# A pack's bytes as far as the CLI reads them: a local entry's header, then the 22-byte
# end-of-central-directory record a whole pack ends in.
PACK = b"PK\x03\x04" + b"\x00" * 100 + b"PK\x05\x06" + b"\x00" * 18


def _jwt(org: str) -> str:
    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{part({'alg': 'HS256'})}.{part({'sub': 'ana', 'org': org})}.sig"


def _plan(sent: dict[str, Any]) -> dict[str, Any]:
    return {
        "org": sent["org"],
        "since": sent["since"],
        "until": sent["until"],
        "role": "org_admin",
        "scope": "caller_reach",
        "scope_statement": MANIFEST_SENTENCES["org_admin"],
        "sections": [{"section": "audit", "bytes": 2048}],
        "estimated_bytes": 2048,
        "max_bytes": 2 * 1024**3,
        "key_id": "ak-1",
        "stream": {"path": "/v1/compliance/pack", "body": sent},
    }


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("LOOM_API_KEY", _jwt("acme"))
    monkeypatch.setenv("LOOM_BASE_URL", SERVER)
    monkeypatch.delenv("LOOM_PROFILE", raising=False)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _serve(
    monkeypatch: pytest.MonkeyPatch, pack: bytes = b"PK-pack", notes: dict[str, Any] | None = None
) -> list[tuple[str, dict]]:
    """A fake server: the plan op answers the plan of what it was sent, with `notes`, the
    stream route the pack's bytes."""
    seen: list[tuple[str, dict]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content) if request.content else {}
        seen.append((request.url.path, sent))
        if request.url.path == "/v1/compliance.export":
            return httpx.Response(200, json={**_plan(sent), **(notes or {})})
        if request.url.path == "/v1/compliance/pack":
            return httpx.Response(200, content=pack, headers={"content-type": "application/zip"})
        return httpx.Response(404, json={})

    real = httpx.AsyncClient

    def client(*args: Any, **kw: Any) -> httpx.AsyncClient:
        kw["transport"] = httpx.MockTransport(respond)
        return real(*args, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return seen


def test_dates_name_whole_days_and_a_time_is_taken_as_given() -> None:
    assert window_of("2026-01-01", "2026-01-31") == (
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 2, 1, tzinfo=UTC),
    )
    assert window_of("2026-01-01T06:00:00Z", "2026-01-31T18:30:00+00:00") == (
        datetime(2026, 1, 1, 6, tzinfo=UTC),
        datetime(2026, 1, 31, 18, 30, tzinfo=UTC),
    )


def test_export_sends_the_sessions_org_and_writes_the_pack(env, monkeypatch, capsys) -> None:
    seen = _serve(monkeypatch, PACK)
    code = sdk_cli.main(["compliance", "export", "--from", "2026-01-01", "--to", "2026-01-31"])
    out = capsys.readouterr().out
    assert code == 0
    assert [path for path, _ in seen] == ["/v1/compliance.export", "/v1/compliance/pack"]
    sent = seen[0][1]
    assert sent["org"] == "acme"
    assert (sent["since"], sent["until"]) == (
        "2026-01-01T00:00:00+00:00",
        "2026-02-01T00:00:00+00:00",
    )
    assert seen[1][1] == sent
    # The window is printed before the download, and the file holds what was streamed.
    assert out.index("Window: 2026-01-01T00:00:00Z to 2026-02-01T00:00:00Z") < out.index("Wrote")
    written = env / "evidence-acme-20260101-20260201.zip"
    assert written.read_bytes() == PACK
    assert written.stat().st_mode & 0o777 == 0o600
    assert not (env / "evidence-acme-20260101-20260201.zip.partial").exists()
    assert "loom compliance verify" in out


def test_check_plans_and_writes_nothing(env, monkeypatch, capsys) -> None:
    seen = _serve(monkeypatch)
    argv = ["compliance", "export", "--from", "2026-01-01", "--to", "2026-01-31", "--check"]
    assert sdk_cli.main([*argv, "--org", "globex", "--json"]) == 0
    assert [path for path, _ in seen] == ["/v1/compliance.export"]
    assert seen[0][1]["org"] == "globex"
    assert json.loads(capsys.readouterr().out)["key_id"] == "ak-1"
    assert list(env.glob("*.zip*")) == []


def test_text_output_ends_with_the_plans_notes(env, monkeypatch, capsys) -> None:
    """Fails when `loom compliance export` prints text without the fields the server did
    not apply and the parts it could not read, or prints them beside `--json`, whose
    answer holds them; or when the command it prints to check the pack is not one a
    shell splits back into the file's name."""
    _serve(monkeypatch, PACK, NOTED)
    argv = ["compliance", "export", "--from", "2026-01-01", "--to", "2026-01-31"]
    assert sdk_cli.main([*argv, "--check"]) == 0
    assert capsys.readouterr().err == NOTES
    assert sdk_cli.main([*argv, "--out", "my pack.zip"]) == 0
    out, err = capsys.readouterr()
    assert out.splitlines()[-1] == "Check it with: loom compliance verify 'my pack.zip'"
    assert err == NOTES
    assert sdk_cli.main([*argv, "--check", "--json"]) == 0
    out, err = capsys.readouterr()
    assert err == "" and json.loads(out)["degraded"] == NOTED["degraded"]


@pytest.mark.parametrize("check", [False, True], ids=["export", "check"])
@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_a_plan_made_without_a_sent_field_exits_1_and_writes_nothing(
    env, monkeypatch, capsys, check: bool, as_json: bool
) -> None:
    """A plan the server made without `read_rows` or `sections` is not the pack asked for:
    no plan is printed and no pack is streamed. The plan stored nothing, so the line asks
    for the same export after the upgrade."""
    seen = _serve(monkeypatch, PACK, {"ignored_args": ["read_rows", "sections", "zz_field"]})
    argv = ["compliance", "export", "--from", "2026-01-01", "--to", "2026-01-31"]
    argv += ["--sections", "audit", "--read-rows"]
    argv += ["--check"] * check + ["--json"] * as_json
    assert sdk_cli.main(argv) == 1
    assert [path for path, _ in seen] == ["/v1/compliance.export"]
    out, err = capsys.readouterr()
    assert out == ""
    assert err == "not applied by this server: sections, read_rows; try again after the upgrade\n"
    assert list(env.glob("*.zip*")) == []


@pytest.mark.parametrize("ignored", [["sections"], ["read_rows"]])
def test_a_field_the_export_did_not_send_stays_a_note(env, monkeypatch, capsys, ignored) -> None:
    """A plan that names `sections` or `read_rows` the command did not send is no plan
    made without a field it asked for: the pack is written, the name is the note on
    standard error, and the command exits 0."""
    seen = _serve(monkeypatch, PACK, {"ignored_args": ignored})
    argv = ["compliance", "export", "--from", "2026-01-01", "--to", "2026-01-31"]
    assert sdk_cli.main(argv) == 0
    assert [path for path, _ in seen] == ["/v1/compliance.export", "/v1/compliance/pack"]
    assert "sections" not in seen[0][1] and "read_rows" not in seen[0][1]
    assert capsys.readouterr().err == f"not applied by the server: {ignored[0]}\n"
    assert (env / "evidence-acme-20260101-20260201.zip").read_bytes() == PACK


def test_declassify_exits_1_on_an_answer_without_a_sent_field(env, monkeypatch, capsys) -> None:
    """Over the SDK's transport, which checks only `audience` of `governance.declassify`,
    an answer that names `reviewed` in `ignored_args` reaches the command, which prints
    neither the preview nor its apply command and exits 1 with the not-applied line."""

    def answer(called: str, sent: dict) -> tuple[int, dict]:
        preview = {"dry_run": True, "count": 1, "preview_sha256": "b" * 64}
        return 200, {**preview, "ignored_args": ["reviewed"]}

    seen = sdk_answers(monkeypatch, answer)
    argv = ["compliance", "declassify", "--namespace", "team", "--run", "r1", "--reviewed"]
    assert sdk_cli.main([*argv, "--dry-run"]) == 1
    assert [called for called, _ in seen] == ["governance.declassify"]
    assert capsys.readouterr() == (
        "",
        "not applied by this server: reviewed; try again after the upgrade\n",
    )


def test_sections_and_read_rows_are_sent_as_given(env, monkeypatch) -> None:
    seen = _serve(monkeypatch)
    argv = ["compliance", "export", "--from", "2026-01-01", "--to", "2026-01-31", "--check"]
    assert sdk_cli.main([*argv, "--sections", "erasures,audit", "--read-rows"]) == 0
    assert seen[0][1]["sections"] == ["erasures", "audit"] and seen[0][1]["read_rows"] is True
    with pytest.raises(SystemExit) as wrong:
        sdk_cli.main([*argv, "--sections", "reads"])
    assert wrong.value.code == 2


@pytest.mark.parametrize("unreachable", [False, True], ids=["refused", "unreachable"])
def test_a_refusal_or_no_server_exits_1(env, monkeypatch, capsys, unreachable: bool) -> None:
    def answer(called: str, sent: dict) -> tuple[int, dict]:
        if unreachable:
            raise httpx.ConnectError("connection refused")
        return 409, {"detail": {"code": "PRECONDITION_FAILED", "message": "an export runs"}}

    sdk_answers(monkeypatch, answer)
    argv = ["compliance", "export", "--from", "2026-01-01", "--to", "2026-01-31"]
    assert sdk_cli.main(argv) == 1
    assert capsys.readouterr().err
    assert list(env.glob("*.zip*")) == []


def test_a_stream_cut_short_exits_2_and_leaves_no_file(env, monkeypatch, capsys) -> None:
    class Cut(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"PK\x03\x04"
            raise httpx.RemoteProtocolError("peer closed connection")

    def respond(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)
        if request.url.path == "/v1/compliance.export":
            return httpx.Response(200, json=_plan(sent))
        return httpx.Response(200, stream=Cut(), headers={"content-type": "application/zip"})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *a, **kw: real(*a, **{**kw, "transport": httpx.MockTransport(respond)}),
    )
    argv = ["compliance", "export", "--from", "2026-01-01", "--to", "2026-01-31"]
    assert sdk_cli.main([*argv, "--out", "pack.zip"]) == 2
    assert "the partial file was deleted" in capsys.readouterr().err
    assert list(env.glob("pack.zip*")) == []


def test_a_stream_that_ends_cleanly_but_short_exits_2_and_leaves_no_file(
    env, monkeypatch, capsys
) -> None:
    """A body that ends with no error but before the pack's end record, as a proxy may
    end a cut stream, is not a pack."""
    _serve(monkeypatch, PACK[:-1])
    argv = ["compliance", "export", "--from", "2026-01-01", "--to", "2026-01-31"]
    assert sdk_cli.main([*argv, "--out", "pack.zip"]) == 2
    assert "the partial file was deleted" in capsys.readouterr().err
    assert list(env.glob("pack.zip*")) == []


@pytest.mark.parametrize("left", ["file", "link"])
def test_a_partial_file_left_at_the_name_is_replaced_never_written_through(
    env, monkeypatch, left: str
) -> None:
    """The partial file is created anew, readable by its owner alone: a file an earlier
    run left there, readable by others, is removed first, and a link there is removed,
    never followed to its target."""
    _serve(monkeypatch, PACK)
    victim = env / "victim"
    victim.write_bytes(b"kept")
    partial = env / "pack.zip.partial"
    if left == "link":
        partial.symlink_to(victim)
    else:
        partial.write_bytes(b"stale")
        partial.chmod(0o644)
    argv = ["compliance", "export", "--from", "2026-01-01", "--to", "2026-01-31"]
    assert sdk_cli.main([*argv, "--out", "pack.zip"]) == 0
    assert victim.read_bytes() == b"kept"
    written = env / "pack.zip"
    assert written.read_bytes() == PACK and written.stat().st_mode & 0o777 == 0o600


def test_a_link_put_at_the_name_after_the_removal_is_refused(tmp_path, monkeypatch) -> None:
    victim = tmp_path / "victim"
    victim.write_bytes(b"kept")
    partial = tmp_path / "pack.zip.partial"
    # Another user's link lands between the removal and the creation.
    monkeypatch.setattr(compliance.os, "remove", lambda path: os.symlink(victim, path))
    with pytest.raises(FileExistsError):
        compliance._private_file(str(partial))
    assert victim.read_bytes() == b"kept"


async def test_export_plans_the_window_when_it_is_given_no_plan(env, monkeypatch) -> None:
    seen = _serve(monkeypatch, PACK)
    async with Agent("acme", base_url=SERVER, api_key=_jwt("acme")) as agent:
        with pytest.raises(TypeError):
            await agent.compliance.export("pack.zip")
        since, until = window_of("2026-01-01", "2026-01-31")
        out = await agent.compliance.export("pack.zip", since=since, until=until)
    assert [path for path, _ in seen] == ["/v1/compliance.export", "/v1/compliance/pack"]
    assert (out["path"], out["bytes"], out["key_id"]) == ("pack.zip", len(PACK), "ak-1")
    assert (env / "pack.zip").read_bytes() == PACK


async def test_a_plan_beside_a_window_is_refused_before_anything_is_sent(env, monkeypatch):
    """A plan holds its own window: one sent beside another would be dropped unseen."""
    seen = _serve(monkeypatch, PACK)
    since, until = window_of("2026-01-01", "2026-01-31")
    async with Agent("acme", base_url=SERVER, api_key=_jwt("acme")) as agent:
        plan = await agent.compliance.plan(since=since, until=until)
        for extra in (
            {"since": since},
            {"until": until},
            {"org": "globex"},
            {"sections": ["audit"]},
            {"read_rows": True},
        ):
            with pytest.raises(TypeError, match="not both"):
                await agent.compliance.export("pack.zip", plan=plan, **extra)
    assert [path for path, _ in seen] == ["/v1/compliance.export"]
    assert not (env / "pack.zip").exists()


async def test_a_pack_is_written_under_session_protection(env, monkeypatch, tmp_path) -> None:
    """The zip is asked for as a zip and read as bytes: no event-stream observer refuses
    it, and no session family is marked protected for it."""
    from loom.session_protection import SessionProtection

    accepted: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content) if request.content else {}
        if request.url.path == "/v1/compliance.export":
            return httpx.Response(200, json=_plan(sent))
        if request.url.path == "/v1/compliance/pack":
            accepted.append(request.headers["Accept"])
            return httpx.Response(200, content=PACK, headers={"content-type": "application/zip"})
        return httpx.Response(404, json={})

    family = SessionProtection.create(base=tmp_path / "family")
    since, until = window_of("2026-01-01", "2026-01-31")
    async with Agent(
        "acme", base_url=SERVER, api_key=_jwt("acme"), session_protection=family
    ) as agent:
        agent.transport._client._transport = httpx.MockTransport(respond)
        out = await agent.compliance.export("pack.zip", since=since, until=until)
    assert accepted == ["application/zip"]
    assert out["bytes"] == len(PACK) and (env / "pack.zip").read_bytes() == PACK
    assert not family.protected


async def test_a_pack_sent_in_small_pieces_is_written_a_mib_at_a_time(env, monkeypatch) -> None:
    """Each write takes a MiB of the stream, not one socket read: a write is a thread hop."""
    pack = PACK[:4] + b"\x00" * (3 << 20) + PACK[-22:]

    class Pieces(httpx.AsyncByteStream):
        async def __aiter__(self):
            for at in range(0, len(pack), 4096):
                yield pack[at : at + 4096]

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/compliance.export":
            return httpx.Response(200, json=_plan(json.loads(request.content)))
        return httpx.Response(200, stream=Pieces(), headers={"content-type": "application/zip"})

    sizes: list[int] = []
    private_file = compliance._private_file

    class Counted:
        def __init__(self, path: str) -> None:
            self._out = private_file(path)

        def write(self, data: bytes) -> int:
            sizes.append(len(data))
            return self._out.write(data)

        def __enter__(self) -> Counted:
            return self

        def __exit__(self, *exc: object) -> None:
            self._out.close()

    monkeypatch.setattr(compliance, "_private_file", Counted)
    since, until = window_of("2026-01-01", "2026-01-31")
    async with Agent("acme", base_url=SERVER, api_key=_jwt("acme")) as agent:
        agent.transport._client._transport = httpx.MockTransport(respond)
        out = await agent.compliance.export("pack.zip", since=since, until=until)
    assert out["bytes"] == len(pack) and (env / "pack.zip").read_bytes() == pack
    assert sizes == [1 << 20] * 3 + [len(pack) - (3 << 20)]


def test_a_file_that_cannot_be_written_exits_1_saying_so(env, monkeypatch, capsys) -> None:
    """A full disk is the local file's failure, not a cut stream."""

    class Full(io.BytesIO):
        def write(self, data: Any) -> int:
            raise OSError(errno.ENOSPC, "No space left on device")

    _serve(monkeypatch, PACK)
    monkeypatch.setattr("loom.compliance._private_file", lambda path: Full())
    argv = ["compliance", "export", "--from", "2026-01-01", "--to", "2026-01-31"]
    assert sdk_cli.main([*argv, "--out", "pack.zip"]) == 1
    err = capsys.readouterr().err
    assert "No space left on device" in err and "partial file" not in err


def _help(parser: argparse.ArgumentParser, *words: str) -> str:
    for word in words:
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        parser = sub.choices[word]
    return parser.format_help()


def test_the_family_names_verify_chain_and_both_parsers_build() -> None:
    """The SDK's `loom compliance` and the server package's (`verify-chain`) share the
    word: each CLI builds its own, with no conflicting subparser."""
    sdk = sdk_cli.build_parser()
    assert "verify-chain" in _help(sdk, "compliance")
    assert "compliance.export" in _help(sdk, "compliance", "export")
    server = argparse.ArgumentParser(prog="loom")
    sub = server.add_subparsers(dest="cmd", required=True)
    for add in app._SUBCOMMAND_BUILDERS:
        add(sub)
    assert "compliance" in _help(server)
    _help(server, "doctor")


@pytest.mark.parametrize(
    ("argv", "server_side"),
    [
        (["compliance", "verify-chain", "--json"], True),
        (["compliance", "export", "--check"], False),
        (["compliance", "verify", "pack.zip"], False),
    ],
)
def test_verify_chain_runs_with_the_checkout_env_and_the_sdk_commands_without(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], server_side: bool
) -> None:
    """`loom compliance verify-chain` reads the server's ClickHouse, so the entrypoint loads
    the checkout's .env before it runs, as for every server command; the SDK's commands
    run with the user's session and never read it."""
    from server.cli import _entrypoint, compliance_chain

    loaded: list[bool] = []
    ran: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(
        _entrypoint, "_load_dotenv_like_the_container", lambda _env_file: loaded.append(True)
    )
    monkeypatch.setattr(app, "run_sdk_command", lambda sent: ran.append(("sdk", sent)) or 0)
    monkeypatch.setattr(compliance_chain, "main", lambda sent: ran.append(("server", sent)) or 0)
    assert _entrypoint.main(argv) == 0
    assert loaded == ([True] if server_side else [])
    assert ran == ([("server", argv[2:])] if server_side else [("sdk", argv)])
