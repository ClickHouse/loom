"""`loom doctor --client` examines the machine a coding agent
runs on. Offline: HTTP is a fake, HOME and TMPDIR are temp dirs, `now` is
fixed. Every failure line names its fix."""

from __future__ import annotations

import argparse
import base64
import json
import os
import plistlib
import pwd
import re
import shlex
import shutil
import socket
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import server.cli.doctor_client as dc
from server.cli import _client
from tests.unit.login_session import empty_home
from tests.unit.sdk_signin_header import NOT_HEADER_TEXT, no_part


def _jwt(**claims: Any) -> str:
    def b64(o: Any) -> str:
        return base64.urlsafe_b64encode(json.dumps(o).encode()).decode().rstrip("=")

    return f"{b64({'alg': 'HS256'})}.{b64(claims)}.sig"


NOW = 1_800_000_000.0
TOKEN = _jwt(
    sub="bob", org="acme", namespaces=["coding", "docs"], roles=["writer"], exp=NOW + 30 * 86400
)


@pytest.fixture(autouse=True)
def _outside_any_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """client_checks reads Claude Code settings from the directory it runs in;
    a call without PWD reads none of the developer's own, nor the machine's
    managed settings, nor the code hook `loom install` put in the developer's
    clients (found as `loom install` finds them, through HOME)."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setitem(dc._CLAUDE_MANAGED_DIRS, sys.platform, tmp_path / "managed")
    monkeypatch.setitem(dc._CLAUDE_MDM_DIRS, sys.platform, tmp_path / "mdm")


def _args(**kw: Any) -> argparse.Namespace:
    base = {"server_url": None, "token": None, "client": True, "json": False}
    base.update(kw)
    return argparse.Namespace(**base)


def _http(
    health: tuple[int, dict[str, Any]] = (
        200,
        {"status": "ok", "build_commit": "abcdef1234", "problems": []},
    ),
    mine: tuple[int, dict[str, Any]] = (
        200,
        {
            "rows": [
                {"namespace": "coding", "role": "writer", "status": "active"},
                {"namespace": "docs", "role": "viewer", "status": "active"},
            ]
        },
    ),
) -> tuple[Any, Any, dict[str, Any]]:
    seen: dict[str, Any] = {}

    def get_json(url: str, token: str, timeout: float) -> tuple[int, dict[str, Any]]:
        seen["get"] = url
        return health

    def post_json(
        base_url: str, op: str, body: dict[str, Any], token: str, timeout: float
    ) -> tuple[int, dict[str, Any]]:
        # The first post is the auth probe; later ones (the recording read)
        # are kept in order.
        seen.setdefault("post", (base_url, op, body, token))
        seen.setdefault("posts", []).append(op)
        return mine

    return get_json, post_json, seen


def _grades(checks: list[tuple[str, str, str]]) -> dict[str, str]:
    return {n: g for n, g, _ in checks}


def _detail(checks: list[tuple[str, str, str]], name: str) -> str:
    return next(d for n, _, d in checks if n == name)


def _refused_token() -> tuple[str, str, str]:
    """A made-up token of three parts that holds a line feed in its last, with the two
    parts before it."""
    head, claims, _signature = _jwt(sub="bob", org="acme", exp=NOW + 30 * 86400).split(".")
    token = f"{head}.{claims}.sk-made\nup-key"
    return token, head, claims


def _no_token_part(checks: list[tuple[str, str, str]], head: str, claims: str) -> bool:
    """Whether no check's detail holds a part of the token `_refused_token` makes up: its
    head, its claims, or either side of the line feed in its last part."""
    return all(
        no_part(detail) and head not in detail and claims not in detail
        for _name, _grade, detail in checks
    )


def _presenting() -> tuple[Any, Any, list[str]]:
    """Stand-ins for the two request functions that keep the token of every call: the
    server answers health, and 200 with no rows to every op."""
    presented: list[str] = []

    def get_json(url: str, token: str, timeout: float) -> tuple[int, dict[str, Any]]:
        presented.append(token)
        return 200, {"status": "ok", "build_commit": "abcdef1234", "problems": []}

    def post_json(
        base_url: str, op: str, body: dict[str, Any], token: str, timeout: float
    ) -> tuple[int, dict[str, Any]]:
        presented.append(token)
        return 200, {"rows": []}

    return get_json, post_json, presented


def _codex_entry(home: Path) -> None:
    """A Codex entry for the server these checks look at by default, which reads its
    bearer from `LOOM_API_KEY`: the entry `loom install --client codex` registers."""
    (home / ".codex").mkdir()
    (home / ".codex" / "config.toml").write_text(
        f'[mcp_servers.loom]\nurl = "{_client.DEFAULT_BASE_URL}/mcp?toolset=coding"\n'
        'bearer_token_env_var = "LOOM_API_KEY"\n'
    )


# ---- resolution mirrors the hooks ----


def test_resolution_order_matches_the_hooks(tmp_path: Path) -> None:
    (tmp_path / ".loom").mkdir()
    (tmp_path / ".loom" / "config.json").write_text(
        json.dumps({"url": "https://cfg/", "token": "cfg.tok", "namespace": "ns-cfg"})
    )
    (tmp_path / ".loom" / "token").write_text("file.tok\n")
    assert _client.resolve_server_url("https://flag/", tmp_path, {}) == (
        "https://flag",
        "--server-url",
    )
    assert _client.resolve_server_url(None, tmp_path, {"LOOM_BASE_URL": "https://env/"}) == (
        "https://env",
        "LOOM_BASE_URL",
    )
    assert _client.resolve_server_url(None, tmp_path, {}) == ("https://cfg", "~/.loom/config.json")
    assert _client.resolve_token(None, tmp_path, {"LOOM_API_KEY": "env.tok"}) == (
        "env.tok",
        "LOOM_API_KEY",
    )
    assert _client.resolve_token(None, tmp_path, {}) == ("cfg.tok", "~/.loom/config.json")
    (tmp_path / ".loom" / "config.json").write_text("{}")
    assert _client.resolve_token(None, tmp_path, {}) == (
        "file.tok",
        str(tmp_path / ".loom" / "token"),
    )
    assert _client.resolve_server_url(None, tmp_path, {}) == (_client.DEFAULT_BASE_URL, "default")
    assert dc.intended_namespace(tmp_path, {"LOOM_NAMESPACE": "x"}, {}) == "x"
    assert dc.intended_namespace(tmp_path, {}, {"namespaces": ["*", "coding"]}) == "coding"
    assert dc.intended_namespace(tmp_path, {}, {}) == "coding"
    # A personal-first token lists its team first and saves to its own namespace.
    personal_first = {"namespaces": ["team", "u-me"], "saves_to": "u-me"}
    assert dc.intended_namespace(tmp_path, {}, personal_first) == "u-me"
    assert dc.intended_namespace(tmp_path, {"LOOM_NAMESPACE": "x"}, personal_first) == "x"
    assert dc.intended_namespace(tmp_path, {}, {**personal_first, "saves_to": 7}) == "team"
    # A blank value is unset: the next source answers, as in the hooks.
    assert dc.intended_namespace(tmp_path, {"LOOM_NAMESPACE": "  "}, personal_first) == "u-me"
    (tmp_path / ".loom" / "config.json").write_text(json.dumps({"namespace": "ns-cfg"}))
    assert dc.intended_namespace(tmp_path, {}, personal_first) == "ns-cfg"
    (tmp_path / ".loom" / "config.json").write_text(json.dumps({"namespace": "  "}))
    assert dc.intended_namespace(tmp_path, {}, personal_first) == "u-me"
    (tmp_path / ".loom" / "token").unlink()
    assert _client.resolve_token(None, tmp_path, {}) == ("", "none")


def test_probe_body_names_a_scoped_tokens_first_namespace() -> None:
    """A per-namespace token gets 400 on an org-only probe, so the probe names
    its first concrete namespace."""
    assert dc.probe_body({"org": "acme", "namespaces": ["jdoe", "clickgap-public"]}) == {
        "org": "acme",
        "namespace": "jdoe",
    }
    assert dc.probe_body({"org": "acme", "namespaces": ["*"]}) == {"org": "acme"}
    assert dc.probe_body({"org": "acme", "namespaces": ["*", "docs"]}) == {
        "org": "acme",
        "namespace": "docs",
    }
    assert dc.probe_body({}) == {"org": "dev"}


# ---- the happy path ----


def test_healthy_client_passes_every_line(tmp_path: Path) -> None:
    get_json, post_json, seen = _http()
    env = {"LOOM_BASE_URL": "https://loom.test", "LOOM_API_KEY": TOKEN}
    checks = dc.client_checks(
        _args(),
        get_json=get_json,
        post_json=post_json,
        home=tmp_path,
        env=env,
        tmp=tmp_path,
        now=NOW,
    )
    g = _grades(checks)
    assert g["client:server"] == "PASS" and "abcdef123" in _detail(checks, "client:server")
    assert g["client:token"] == "PASS" and "bob @ acme" in _detail(checks, "client:token")
    assert g["client:auth"] == "PASS"
    assert g["client:namespace"] == "PASS" and "'coding' as writer" in _detail(
        checks, "client:namespace"
    )
    assert g["client:reads"] == "PASS" and "2 namespace(s): coding, docs" in _detail(
        checks, "client:reads"
    )
    assert g["client:flush"] == "PASS"
    assert seen["get"] == "https://loom.test/v1/health"
    assert seen["post"] == (
        "https://loom.test",
        "namespace.list_mine",
        {"org": "acme", "namespace": "coding"},
        TOKEN,
    )
    # no ~/.claude or ~/.codex here: no client-wiring lines, no noise
    assert not [n for n in g if n.startswith("client:claude-code") or n.startswith("client:codex")]


@pytest.mark.parametrize("as_json", [False, True])
def test_doctor_prints_names_without_quoting_nested_claims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, as_json: bool
) -> None:
    from server.cli import doctor

    nested = {"private": "unrelated-claim"}
    token = _jwt(sub=nested, org="acme", namespaces=[nested, "coding"], extra=nested)
    get_json, post_json, seen = _http()
    monkeypatch.setattr(doctor, "_run_doctor_checks", lambda *_: [("python", "PASS", "3.12")])
    monkeypatch.setattr(doctor, "_doctor_problems", list)
    monkeypatch.setattr(
        doctor,
        "_client_checks",
        lambda args: dc.client_checks(
            args,
            get_json=get_json,
            post_json=post_json,
            home=tmp_path,
            env={"LOOM_API_KEY": token},
            tmp=tmp_path,
            now=NOW,
        ),
    )
    doctor._cmd_doctor(_args(json=as_json))
    out = capsys.readouterr().out
    assert token not in out and "unrelated-claim" not in out
    assert seen["post"][2] == {"org": "acme", "namespace": "coding"}
    assert "client:namespace" in out and "'coding' as writer" in out


@pytest.mark.parametrize(
    ("claims", "shown"),
    [
        ({}, "[]"),
        ({"namespaces": []}, "[]"),
        ({"namespaces": ["*"]}, "['*']"),
        ({"namespaces": {}}, "[(name not shown)]"),
        ({"namespaces": None}, "[(name not shown)]"),
        ({"namespaces": False}, "[(name not shown)]"),
    ],
)
def test_token_line_shows_a_wildcard_only_when_stated(claims: dict[str, Any], shown: str) -> None:
    check = dc.token_check(
        "t", "LOOM_API_KEY", {"sub": "bob", **claims}, NOW, _client.DEFAULT_BASE_URL, agent=False
    )
    assert check[2].endswith(f"namespaces {shown}")


def test_token_line_keeps_the_subject_and_org_on_one_line() -> None:
    claims = {"sub": "team\nmember", "org": "acme\rbranch", "namespaces": ["coding"]}
    check = dc.token_check("t", "LOOM_API_KEY", claims, NOW, _client.DEFAULT_BASE_URL, agent=False)
    assert check == (
        "client:token",
        "PASS",
        r"user team\nmember @ acme\rbranch from LOOM_API_KEY; namespaces ['coding']",
    )


# ---- each way the first hour goes silent ----

# The auth line after a failed server line, whether the address gave no answer or a redirect.
_AUTH_SKIPPED = "skipped: the `client:server` check failed"


def test_unreachable_server_fails_and_skips_auth(tmp_path: Path) -> None:
    get_json, post_json, _ = _http(health=(0, {"detail": "ConnectionRefusedError"}))
    checks = dc.client_checks(
        _args(),
        get_json=get_json,
        post_json=post_json,
        home=tmp_path,
        env={"LOOM_API_KEY": TOKEN},
        tmp=tmp_path,
        now=NOW,
    )
    g = _grades(checks)
    assert g["client:server"] == "FAIL" and "loom up" in _detail(checks, "client:server")
    assert g["client:auth"] == "WARN"
    assert _detail(checks, "client:auth") == _AUTH_SKIPPED


@pytest.mark.parametrize("status", [300, 301, 308, 399])
def test_a_server_that_answers_a_redirect_fails_and_is_sent_no_token(
    tmp_path: Path, status: int
) -> None:
    """Fails when the doctor passes the server line of an address that answers a
    redirect, ends that line without the sentence that says which address to give, says
    in the auth line that the address did not answer, or sends that address a request of
    its own that carries the token."""
    presented: list[str] = []

    def get_json(url: str, token: str, timeout: float) -> tuple[int, dict[str, Any]]:
        presented.append(token)
        return status, {"detail": _client.REDIRECT_NOT_FOLLOWED}

    def post_json(
        base_url: str, op: str, body: dict[str, Any], token: str, timeout: float
    ) -> tuple[int, dict[str, Any]]:
        presented.append(token)
        return status, {"detail": _client.REDIRECT_NOT_FOLLOWED}

    checks = dc.client_checks(
        _args(),
        get_json=get_json,
        post_json=post_json,
        home=tmp_path,
        env={"LOOM_BASE_URL": "http://loom.example", "LOOM_API_KEY": TOKEN},
        tmp=tmp_path,
        now=NOW,
    )
    assert _grades(checks)["client:server"] == "FAIL"
    assert _detail(checks, "client:server") == (
        f"http://loom.example (from LOOM_BASE_URL) answers HTTP {status}. Fix: the address "
        "answers a redirect, which loom commands do not follow: give the address it "
        "redirects to (LOOM_BASE_URL, or `url` in ~/.loom/config.json)."
    )
    assert _grades(checks)["client:auth"] == "WARN"
    assert _detail(checks, "client:auth") == _AUTH_SKIPPED
    # The health read carries no token, and no request of the doctor's own follows it.
    assert presented == [""]


def test_rejected_token_is_the_named_cause_of_vanishing_captures(tmp_path: Path) -> None:
    get_json, post_json, _ = _http(
        mine=(401, {"detail": {"code": "AUTH_INVALID", "message": "signature mismatch"}})
    )
    checks = dc.client_checks(
        _args(),
        get_json=get_json,
        post_json=post_json,
        home=tmp_path,
        env={"LOOM_API_KEY": TOKEN},
        tmp=tmp_path,
        now=NOW,
    )
    d = _detail(checks, "client:auth")
    assert _grades(checks)["client:auth"] == "FAIL"
    assert "signature mismatch" in d and "captures vanish" in d and "mint" in d
    assert _grades(checks)["client:namespace"] == "WARN"


def test_a_rejected_token_tells_an_agent_to_drop_it_not_to_sign_up(tmp_path: Path) -> None:
    get_json, post_json, _ = _http(
        mine=(401, {"detail": {"code": "AUTH_INVALID", "message": "expired"}})
    )
    env = {"LOOM_API_KEY": TOKEN, "LOOM_CLIENT_ID": "ci", "LOOM_WORKLOAD_TOKEN": "proof"}
    checks = dc.client_checks(
        _args(),
        get_json=get_json,
        post_json=post_json,
        home=tmp_path,
        env=env,
        tmp=tmp_path,
        now=NOW,
    )
    d = _detail(checks, "client:auth")
    assert _grades(checks)["client:auth"] == "FAIL"
    assert "drop --token and LOOM_API_KEY" in d and "namespace.list_mine" in d
    assert "loom init" not in d
    assert "so a rejected one makes captures vanish" in d


@pytest.mark.parametrize(
    ("claims", "grade"),
    [({"exp": NOW - 7200}, "FAIL"), ({"exp": NOW + 3600}, "WARN"), ({}, "FAIL")],
)
def test_an_agents_bad_token_gets_the_same_fix_as_a_rejected_one(
    claims: dict[str, Any], grade: str
) -> None:
    check = dc.token_check("t", "LOOM_API_KEY", claims, NOW, _client.DEFAULT_BASE_URL, agent=True)
    assert check[1] == grade
    assert "drop --token and LOOM_API_KEY" in check[2]
    assert "mint" not in check[2] and "re-copy" not in check[2]


def test_viewer_on_the_write_namespace_fails_with_the_writer_fix(tmp_path: Path) -> None:
    get_json, post_json, _ = _http(
        mine=(200, {"rows": [{"namespace": "coding", "role": "viewer", "status": "active"}]})
    )
    checks = dc.client_checks(
        _args(),
        get_json=get_json,
        post_json=post_json,
        home=tmp_path,
        env={"LOOM_API_KEY": TOKEN},
        tmp=tmp_path,
        now=NOW,
    )
    d = _detail(checks, "client:namespace")
    assert _grades(checks)["client:namespace"] == "FAIL" and "needs writer" in d


@pytest.mark.parametrize(
    ("extra", "role", "status", "effective", "read", "grade"),
    [
        ({}, "jwt", "active", "viewer", True, "FAIL"),
        ({}, "jwt", "active", "writer", True, "PASS"),
        ({}, "jwt", "active", "admin", True, "PASS"),
        ({}, "jwt", "active", None, False, "FAIL"),
        ({"creator": "carol"}, "admin", "active", "viewer", True, "FAIL"),
        ({"creator": "carol"}, "admin", "active", None, True, "FAIL"),
        ({"ns_roles": {"coding": "writer"}}, "admin", "active", "writer", False, "FAIL"),
        ({"ns_roles": {"coding": "writer"}}, "admin", "active", "writer", True, "PASS"),
        ({}, "admin", "pending", None, True, "FAIL"),
    ],
)
def test_hooks_need_this_tokens_write_role(
    tmp_path: Path,
    extra: dict[str, Any],
    role: str,
    status: str,
    effective: str | None,
    read: bool,
    grade: str,
) -> None:
    row = {"namespace": "coding", "role": role, "status": status, "token_role": effective}
    get_json, post_json, _ = _http(mine=(200, {"token_roles_read": read, "rows": [row]}))
    token = _jwt(
        sub="bob", org="acme", namespaces=["coding"], roles=["writer"], exp=NOW + 86400, **extra
    )
    checks = dc.client_checks(
        _args(),
        get_json=get_json,
        post_json=post_json,
        home=tmp_path,
        env={"LOOM_API_KEY": token},
        tmp=tmp_path,
        now=NOW,
    )
    assert _grades(checks)["client:auth"] == "PASS"
    assert _grades(checks)["client:namespace"] == grade
    if grade == "PASS":
        assert f"as {effective}" in _detail(checks, "client:namespace")
    elif effective == "viewer":
        assert "needs writer" in _detail(checks, "client:namespace")
    elif not read:
        assert "could not confirm" in _detail(checks, "client:namespace")
        assert _grades(checks)["client:reads"] == "WARN"
        assert "could not confirm" in _detail(checks, "client:reads")
        assert "reads 0" not in _detail(checks, "client:reads")
    else:
        assert "no active grant" in _detail(checks, "client:namespace")
        assert _grades(checks)["client:reads"] == "PASS"
        assert "coding" not in _detail(checks, "client:reads")


@pytest.mark.parametrize("read", [False, True])
def test_no_grant_on_the_write_namespace_suggests_only_writable_memory(
    tmp_path: Path, read: bool
) -> None:
    rows = [
        {"namespace": "docs", "role": "admin", "status": "active"},
        {"namespace": "manual", "role": "viewer", "status": "active"},
        {"namespace": "waiting", "role": "writer", "status": "pending"},
        {"namespace": "limited", "role": "jwt", "token_role": None, "status": "active"},
        *[
            {"namespace": kind, "role": "writer", "status": "active", "kind": kind}
            for kind in ("tracker", "qa", "bench", "code", "collection")
        ],
    ]
    get_json, post_json, _ = _http(mine=(200, {"rows": rows, "token_roles_read": read}))
    env = {"LOOM_API_KEY": TOKEN, "LOOM_NAMESPACE": "team-x"}
    checks = dc.client_checks(
        _args(),
        get_json=get_json,
        post_json=post_json,
        home=tmp_path,
        env=env,
        tmp=tmp_path,
        now=NOW,
    )
    d = _detail(checks, "client:namespace")
    assert _grades(checks)["client:namespace"] == "FAIL" and "'team-x'" in d and "docs" in d
    assert all(
        n not in d
        for n in ("manual", "waiting", "limited", "tracker", "qa", "bench", "code", "collection")
    )
    assert _grades(checks)["client:reads"] == ("PASS" if read else "WARN")


def test_token_lines_expired_soon_and_missing() -> None:
    assert (
        dc.token_check(
            _jwt(exp=NOW - 7200, sub="a", org="o"),
            "LOOM_API_KEY",
            {"exp": NOW - 7200},
            NOW,
            _client.DEFAULT_BASE_URL,
            agent=False,
        )[1]
        == "FAIL"
    )
    soon = dc.token_check(
        "t",
        "LOOM_API_KEY",
        {"exp": NOW + 3600, "sub": "a", "org": "o"},
        NOW,
        _client.DEFAULT_BASE_URL,
        agent=False,
    )
    assert soon[1] == "WARN" and "expires in 1 h" in soon[2]
    assert dc.token_check("", "none", {}, NOW, _client.DEFAULT_BASE_URL, agent=False)[1] == "WARN"
    assert (
        dc.token_check("not-a-jwt", "LOOM_API_KEY", {}, NOW, _client.DEFAULT_BASE_URL, agent=False)[
            1
        ]
        == "FAIL"
    )
    sa = dc.token_check(
        "t",
        "LOOM_API_KEY",
        {"sub": "sa:x", "org": "o", "sa": True, "namespaces": ["n"]},
        NOW,
        _client.DEFAULT_BASE_URL,
        agent=False,
    )
    assert sa[1] == "PASS" and sa[2].startswith("service account sa:x @ o")


@pytest.mark.parametrize("copy", ["no copy", "the same token", "another token"])
def test_a_token_a_header_cannot_carry_fails_the_token_line_and_is_presented_to_no_one(
    tmp_path: Path, copy: str
) -> None:
    """Fails when the client checks hand a token that holds a character outside
    printable ASCII to a request, grade it other than FAIL with the line that names its
    source and the fix, hold a part of it in a line, or leave out the checks after it;
    or when a copy of the same token in the config file is reported as a different one,
    or a copy that differs is not reported, or is reported with words about a run that
    passes or advice to paste the refused token elsewhere."""
    token, head, claims = _refused_token()
    if copy != "no copy":
        (tmp_path / ".loom").mkdir()
        saved = token if copy == "the same token" else TOKEN
        (tmp_path / ".loom" / "config.json").write_text(json.dumps({"token": saved}))
    get_json, post_json, presented = _presenting()
    checks = dc.client_checks(
        _args(),
        get_json=get_json,
        post_json=post_json,
        home=tmp_path,
        env={"LOOM_API_KEY": token},
        tmp=tmp_path,
        now=NOW,
    )
    g = _grades(checks)
    line = f"the token from LOOM_API_KEY {NOT_HEADER_TEXT}"
    assert (g["client:token"], _detail(checks, "client:token")) == (
        "FAIL",
        f"{line}. Fix: re-copy it.",
    )
    assert (g["client:auth"], _detail(checks, "client:auth")) == (
        "WARN",
        "skipped: no token to present",
    )
    assert presented and not any(presented)
    assert _no_token_part(checks, head, claims)
    assert {"client:namespace", "client:recording", "client:reads", "client:flush"} <= set(g)
    assert ("client:token-shadow" in g) == (copy == "another token")
    if copy == "another token":
        assert _detail(checks, "client:token-shadow") == (
            "~/.loom/config.json `token` hold(s) a different token from the one LOOM_API_KEY "
            "gave this run, which the `client:token` line refuses: that line has the fix."
        )


def test_a_refused_token_gets_an_agent_the_agents_fix() -> None:
    """Fails when the token line of a token a header cannot carry tells an agent to copy
    it again: an agent drops the flag and the variable."""
    line = f"the token from --token {NOT_HEADER_TEXT}"
    check = dc.token_check(
        "", "--token", {}, NOW, _client.DEFAULT_BASE_URL, agent=True, refused=line
    )
    assert check[:2] == ("client:token", "FAIL") and check[2].startswith(f"{line}. Fix: drop ")
    assert "re-copy" not in check[2]


def test_degraded_server_warns_with_the_error_codes() -> None:
    get_json, _, _ = _http(
        health=(
            503,
            {
                "status": "degraded",
                "build_commit": "b",
                "problems": [
                    {"code": "fake_llm", "severity": "error"},
                    {"code": "x", "severity": "warn"},
                    {"code": "code_tier_failing", "severity": "error"},
                ],
            },
        )
    )
    (name, grade, detail), _ = dc.server_check("https://h", "LOOM_BASE_URL", get_json)
    assert (
        grade == "WARN"
        and "fake_llm" in detail
        and "x" not in detail.split("reports")[1].split(".")[0].replace("fake_llm", "")
        and "code_tier_failing" not in detail
    )


def test_a_repositorys_failing_tier_does_not_make_the_server_warn() -> None:
    get_json, _, _ = _http(
        health=(
            200,
            {
                "status": "ok",
                "build_commit": "b",
                "problems": [{"code": "code_tier_failing", "severity": "error"}],
            },
        )
    )
    (name, grade, detail), _ = dc.server_check("https://h", "LOOM_BASE_URL", get_json)
    assert grade == "PASS" and "status ok" in detail


def test_session_search_gaps_are_warn_lines_naming_the_operator() -> None:
    from server.knowledge.domain.session_refs import GAP_EXTRACTION_OFF, GAP_NO_EMBEDDER

    assert dc.session_gap_checks({"extraction_queue_enabled": True, "fake_embedding": False}) == []
    # a server that does not answer the field shows no gap
    assert dc.session_gap_checks({}) == []
    assert dc.session_gap_checks({"extraction_queue_enabled": False, "fake_embedding": True}) == [
        ("client:session_search", "WARN", GAP_EXTRACTION_OFF),
        ("client:session_search", "WARN", GAP_NO_EMBEDDER),
    ]
    # `fake_embedding` is true for the fake and for an embedder without its key or the
    # fastembed package, each with its own fix: the line points at the doctor, which names it.
    assert "LOOM_EMBEDDING_MODEL" not in GAP_NO_EMBEDDER
    assert GAP_NO_EMBEDDER.startswith("unavailable: session search by meaning — ")
    assert GAP_NO_EMBEDDER.endswith(
        "the Loom operator fixes the embedder problem `loom doctor` names"
    )


_AUDIT_WARN = {
    "code": "audit_writes_dropped",
    "severity": "warn",
    "message": "This process could not write 3 audit rows since it started.",
    "fix": "Read this process's log.",
}


def test_the_servers_warn_problems_are_warn_lines_with_their_fix() -> None:
    """A `warn` of the server, and an `error` that does not degrade it, is a line of its
    own: the `client:server` line names only the errors of a degraded server, so without
    these a client's doctor says nothing of them. An entry the dashboard banner would
    drop (no `code` or `message`) gives no line."""
    health = {
        "problems": [
            _AUDIT_WARN,
            {"code": "dev_jwt_secret", "severity": "warn", "message": "The dev secret."},
            {"code": "revocation_stale", "severity": "warn", "fix": "Wait."},
            {"code": "code_tier_failing", "severity": "error", "message": "1 tier.", "fix": "F."},
            {"code": "pending_migrations", "severity": "error", "message": "m", "fix": "f"},
            {"code": "workers_lease_absent", "severity": "info", "message": "m", "fix": "f"},
            "not an entry",
            {"severity": "warn", "message": "m", "fix": "f"},
        ]
    }
    assert dc.server_warning_checks(health) == [
        (
            "client:server:audit_writes_dropped",
            "WARN",
            "This process could not write 3 audit rows since it started. "
            "Fix: Read this process's log.",
        ),
        ("client:server:dev_jwt_secret", "WARN", "The dev secret."),
        ("client:server:code_tier_failing", "WARN", "1 tier. Fix: F."),
    ]
    assert dc.server_warning_checks({}) == []
    assert dc.server_warning_checks({"problems": "x"}) == []
    # A fix that is empty or not text prints the message alone; a code that is empty or
    # not text gives no line, whatever its severity.
    odd = [
        {"code": "a", "severity": "warn", "message": "m", "fix": ""},
        {"code": "b", "severity": "warn", "message": "m", "fix": 3},
        {"code": "", "severity": "warn", "message": "m"},
        {"code": ["c"], "severity": "error", "message": "m"},
        {"code": "d", "severity": "warn", "message": ""},
    ]
    assert dc.server_warning_checks({"problems": odd}) == [
        ("client:server:a", "WARN", "m"),
        ("client:server:b", "WARN", "m"),
    ]


def test_client_checks_print_the_servers_warnings_after_the_server_line(tmp_path: Path) -> None:
    """The warnings follow the line of the server that reported them. A degraded server
    keeps its one line naming the error codes, and its warnings are still printed."""

    def lines(health: tuple[int, dict[str, Any]]) -> list[tuple[str, str, str]]:
        get_json, post_json, _ = _http(health=health)
        return dc.client_checks(
            _args(),
            get_json=get_json,
            post_json=post_json,
            home=tmp_path,
            env={"LOOM_BASE_URL": "https://loom.test", "LOOM_API_KEY": TOKEN},
            tmp=tmp_path,
            now=NOW,
        )

    ok = lines((200, {"status": "ok", "build_commit": "b", "problems": [_AUDIT_WARN]}))
    assert [(n, g) for n, g, _ in ok[:2]] == [
        ("client:server", "PASS"),
        ("client:server:audit_writes_dropped", "WARN"),
    ]
    assert ok[1][2] == f"{_AUDIT_WARN['message']} Fix: {_AUDIT_WARN['fix']}"

    fake_llm = {"code": "fake_llm", "severity": "error", "message": "m", "fix": "f"}
    degraded = lines(
        (503, {"status": "degraded", "build_commit": "b", "problems": [fake_llm, _AUDIT_WARN]})
    )
    assert _grades(degraded)["client:server"] == "WARN"
    assert "fake_llm" in _detail(degraded, "client:server")
    assert "client:server:fake_llm" not in _grades(degraded)
    assert [(n, g) for n, g, _ in degraded[:2]] == [
        ("client:server", "WARN"),
        ("client:server:audit_writes_dropped", "WARN"),
    ]


def test_capture_review_switch_reads_the_variable_then_the_config(tmp_path: Path) -> None:
    (tmp_path / ".loom").mkdir()
    assert dc.capture_review_switch(tmp_path, {}) is None
    (tmp_path / ".loom" / "config.json").write_text(json.dumps({"capture_review": True}))
    assert dc.capture_review_switch(tmp_path, {}) is True
    assert dc.capture_review_switch(tmp_path, {"LOOM_CAPTURE_REVIEW": "off"}) is False
    assert dc.capture_review_switch(tmp_path, {"LOOM_CAPTURE_REVIEW": "ON"}) is True


def test_capture_review_gap_names_the_token_or_the_shared_namespace() -> None:
    name = "client:capture_review"
    assert dc.capture_review_checks(None, False, None, "ns") == []
    assert dc.capture_review_checks(True, True, {"total": 0, "expiring_3d": 0}, "ns") == []
    # token-cause gap line for a personal namespace
    assert dc.capture_review_checks(True, False, None, "personal-dev", shaped=True) == [
        (
            name,
            "WARN",
            "unavailable: capture review — this token does not act as personal-dev's owner; "
            'use a "My coding agent" token',
        )
    ]
    assert dc.capture_review_checks(True, False, None, "team") == [
        (
            name,
            "WARN",
            "unavailable: capture review — team is shared; "
            "memories from your sessions there are saved and used as before",
        )
    ]
    assert dc.capture_review_checks(True, True, {"total": 3}, "ns") == [
        (
            name,
            "WARN",
            "unavailable: capture review — the server does not support it yet; upgrade the server",
        )
    ]


def test_capture_review_probe_asks_only_with_the_switch_on() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    own = {"own": False}

    def post_json(
        base: str, op: str, body: dict[str, Any], token: str, timeout: float
    ) -> tuple[int, dict[str, Any]]:
        calls.append((op, body))
        if op == "namespace.get":
            return 200, {"found": True, "own_with_personal_token": True, **own}
        return 200, {"total": 3}

    assert dc.capture_review_probe("https://h", "t", "o", "personal-dev", post_json, False) == []
    assert calls == []
    # Not own: the gap line, and no count.
    checks = dc.capture_review_probe("https://h", "t", "o", "personal-dev", post_json, True)
    assert [c[1] for c in checks] == ["WARN"]
    assert "does not act as personal-dev's owner" in checks[0][2]
    assert [op for op, _ in calls] == ["namespace.get"]
    # Own: the count, here from a server that lacks `expiring_3d`.
    calls.clear()
    own["own"] = True
    checks = dc.capture_review_probe("https://h", "t", "o", "personal-dev", post_json, True)
    assert "does not support it yet" in checks[0][2]
    assert calls[1] == (
        "memory.proposals",
        {"org": "o", "namespace": "personal-dev", "count_only": True, "mine": True},
    )


# ---- client wiring ----


def test_claude_code_wiring_is_read_from_the_files_claude_code_reads(tmp_path: Path) -> None:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "loom": {"type": "http", "url": "https://loom.test/mcp?toolset=coding"}
                }
            }
        )
    )
    checks = dc.claude_code_checks(tmp_path, "https://loom.test")
    g = _grades(checks)
    assert g["client:claude-code:mcp"] == "PASS"
    assert g["client:claude-code:plugin"] == "WARN"
    assert (
        "claude plugin marketplace update loom && "
        'claude plugin install clickhouse-loom@loom --config "server_url=https://loom.test/mcp?toolset=coding'
        '&schema_profile=plugin"' in _detail(checks, "client:claude-code:plugin")
    )
    # a trailing slash on the base gives no empty path segment
    trailing = dc.claude_code_checks(tmp_path, "https://loom.test/")
    assert '"server_url=https://loom.test/mcp?' in _detail(trailing, "client:claude-code:plugin")
    # a different server is not "registered" (no plugin yet either)
    assert (
        _grades(dc.claude_code_checks(tmp_path, "https://other.test"))["client:claude-code:mcp"]
        == "WARN"
    )
    (tmp_path / ".claude" / "plugins" / "data" / "loom").mkdir(parents=True)
    assert (
        _grades(dc.claude_code_checks(tmp_path, "https://loom.test"))["client:claude-code:plugin"]
        == "PASS"
    )


@pytest.mark.parametrize(
    "ids", [["loom@loom"], ["clickhouse-loom@loom", "loom@loom"]], ids=["alone", "both"]
)
def test_a_loom_at_loom_install_is_told_to_reinstall(tmp_path: Path, ids: list[str]) -> None:
    record = tmp_path / ".claude" / "plugins" / "installed_plugins.json"
    record.parent.mkdir(parents=True)
    install = [{"scope": "user", "installPath": str(tmp_path / "p")}]
    record.write_text(json.dumps({"version": 2, "plugins": dict.fromkeys(ids, install)}))
    checks = dc.claude_code_checks(tmp_path, "https://loom.test")
    assert _grades(checks)["client:claude-code:plugin"] == "WARN"
    assert _detail(checks, "client:claude-code:plugin").endswith(
        "Fix: `claude plugin marketplace update loom && claude plugin uninstall loom@loom "
        "&& claude plugin install clickhouse-loom@loom "
        '--config "server_url=https://loom.test/mcp?toolset=coding&schema_profile=plugin"`, '
        "with a `--config` for each other option that was set, `token=…` too if one was set."
    )
    # A disabled loom@loom does not load. With nothing else installed the
    # doctor says so; clickhouse-loom@loom beside it still counts.
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"loom@loom": False}})
    )
    disabled = dc.claude_code_checks(tmp_path, "https://loom.test")
    if ids == ["loom@loom"]:
        assert _grades(disabled)["client:claude-code:plugin"] == "WARN"
        assert "not installed" in _detail(disabled, "client:claude-code:plugin")
        assert _grades(disabled)["client:claude-code:mcp"] == "WARN"
    else:
        assert _grades(disabled)["client:claude-code:plugin"] == "PASS"
        # every recorded id disabled: installed, not missing
        settings = {"enabledPlugins": {"loom@loom": False, "clickhouse-loom@loom": False}}
        (tmp_path / ".claude" / "settings.json").write_text(json.dumps(settings))
        off = dc.claude_code_checks(tmp_path, "https://loom.test")
        assert _grades(off)["client:claude-code:plugin"] == "WARN"
        assert "installed but disabled" in _detail(off, "client:claude-code:plugin")
        assert "`claude plugin enable clickhouse-loom@loom`" in _detail(
            off, "client:claude-code:plugin"
        )
        # the MCP check does not contradict it with "not installed"
        assert "not installed" not in _detail(off, "client:claude-code:mcp")
        assert "is disabled" in _detail(off, "client:claude-code:mcp")
    (tmp_path / ".claude" / "settings.json").unlink()
    record.write_text(json.dumps({"version": 2, "plugins": {"clickhouse-loom@loom": install}}))
    assert (
        _grades(dc.claude_code_checks(tmp_path, "https://loom.test"))["client:claude-code:plugin"]
        == "PASS"
    )


def test_the_project_settings_decide_whether_the_plugin_loads(tmp_path: Path) -> None:
    """Claude Code applies the user's enabledPlugins, then the project's
    settings.json, then its settings.local.json."""
    home, project = tmp_path / "home", tmp_path / "repo"
    record = home / ".claude" / "plugins" / "installed_plugins.json"
    record.parent.mkdir(parents=True)
    install = [{"scope": "user", "installPath": str(tmp_path / "p")}]
    record.write_text(json.dumps({"version": 2, "plugins": {"clickhouse-loom@loom": install}}))
    off = {"enabledPlugins": {"clickhouse-loom@loom": False}}
    on = {"enabledPlugins": {"clickhouse-loom@loom": True}}
    (home / ".claude" / "settings.json").write_text(json.dumps(off))
    (project / ".claude").mkdir(parents=True)

    def grade() -> str:
        checks = dc.claude_code_checks(home, "https://loom.test", project=project)
        return _grades(checks)["client:claude-code:plugin"]

    assert grade() == "WARN"  # disabled for the user, nothing in the project
    (project / ".claude" / "settings.json").write_text(json.dumps(on))
    assert grade() == "PASS"
    (project / ".claude" / "settings.local.json").write_text(json.dumps(off))
    assert grade() == "WARN"
    # another directory does not see this project's settings
    elsewhere = dc.claude_code_checks(home, "https://loom.test", project=tmp_path / "other")
    assert _grades(elsewhere)["client:claude-code:plugin"] == "WARN"
    # `loom doctor` passes the directory it runs in (PWD)
    (project / ".claude" / "settings.local.json").unlink()
    get_json, post_json, _ = _http()
    env = {"LOOM_BASE_URL": "https://loom.test", "LOOM_API_KEY": TOKEN, "PWD": str(project)}
    checks = dc.client_checks(
        _args(), get_json=get_json, post_json=post_json, home=home, env=env, tmp=tmp_path, now=NOW
    )
    assert _grades(checks)["client:claude-code:plugin"] == "PASS"


def test_a_plugin_the_managed_settings_turn_off_asks_whoever_sets_them(tmp_path: Path) -> None:
    """`claude plugin enable` cannot outrank the managed settings: when they
    turn the plugin off, the fix names them instead."""
    record = tmp_path / ".claude" / "plugins" / "installed_plugins.json"
    record.parent.mkdir(parents=True)
    install = [{"scope": "user", "installPath": str(tmp_path / "p")}]
    record.write_text(json.dumps({"version": 2, "plugins": {"clickhouse-loom@loom": install}}))
    remote = tmp_path / ".claude" / "remote-settings.json"
    remote.write_text(json.dumps({"enabledPlugins": {"clickhouse-loom@loom": False}}))

    def detail() -> str:
        return _detail(
            dc.claude_code_checks(tmp_path, "https://loom.test"), "client:claude-code:plugin"
        )

    assert f"turned off in the managed settings in {remote}" in detail()
    assert "ask whoever sets them" in detail()
    assert "claude plugin enable" not in detail()
    # The user's own false, under managed settings that leave the plugin alone.
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"clickhouse-loom@loom": False}})
    )
    remote.write_text(json.dumps({"enabledPlugins": {"other@x": True}}))
    assert "`claude plugin enable clickhouse-loom@loom`" in detail()
    assert "managed settings" not in detail()
    # Beside a loom@loom that loads, the move to clickhouse-loom@loom waits for
    # whoever keeps it off: moving first would leave no plugin.
    both = {"clickhouse-loom@loom": install, "loom@loom": install}
    record.write_text(json.dumps({"version": 2, "plugins": both}))
    (tmp_path / ".claude" / "settings.json").write_text("{}")
    remote.write_text(json.dumps({"enabledPlugins": {"clickhouse-loom@loom": False}}))
    assert detail().startswith("`loom@loom` is installed")
    assert f"The managed settings in {remote}, which override every other" in detail()
    assert "settings file, turn clickhouse-loom@loom off" in detail()
    assert "ask whoever sets them to turn it on, then `claude plugin marketplace update" in detail()
    remote.write_text(json.dumps({"enabledPlugins": {"clickhouse-loom@loom": True}}))
    assert "managed settings" not in detail()  # the managed settings turn it on: the plain move
    remote.unlink()
    assert "managed settings" not in detail()  # nothing keeps it off: the plain move


def test_the_start_dir_and_the_managed_settings_decide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude Code applies the project settings of the directory it started
    in, wherever its Bash tool has moved since, and over every file its
    managed settings: the highest admin source that sets a key (the
    server-managed cache, the configuration profiles or HKLM, the managed
    files), every one with `managedSourcesBehavior: "merge"`, and HKCU only
    when none sets one."""
    home, project = tmp_path / "home", tmp_path / "ré😀po"
    record = home / ".claude" / "plugins" / "installed_plugins.json"
    record.parent.mkdir(parents=True)
    install = [{"scope": "user", "installPath": str(tmp_path / "p")}]
    record.write_text(json.dumps({"version": 2, "plugins": {"clickhouse-loom@loom": install}}))
    (project / ".claude").mkdir(parents=True)
    (project / "server").mkdir()
    off = {"enabledPlugins": {"clickhouse-loom@loom": False}}
    on = {"enabledPlugins": {"clickhouse-loom@loom": True}}
    (project / ".claude" / "settings.json").write_text(json.dumps(off))
    get_json, post_json, _ = _http()
    env = {
        "LOOM_BASE_URL": "https://loom.test",
        "LOOM_API_KEY": TOKEN,
        "PWD": str(project / "server"),
        "CLAUDE_CODE_SESSION_ID": "s-1",
    }

    def grade() -> str:
        checks = dc.client_checks(
            _args(),
            get_json=get_json,
            post_json=post_json,
            home=home,
            env=env,
            tmp=tmp_path,
            now=NOW,
        )
        return _grades(checks)["client:claude-code:plugin"]

    assert grade() == "PASS"  # no transcript: the subdirectory, with no settings
    # One `-` per UTF-16 unit: two for the emoji.
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(tmp_path.resolve())) + "-r---po"
    (home / ".claude" / "projects" / slug).mkdir(parents=True)
    transcript = home / ".claude" / "projects" / slug / "s-1.jsonl"
    transcript.write_text("")
    assert grade() == "WARN"  # the start directory's settings disable it
    # Moved outside the start directory's tree: the transcript records it.
    env["PWD"] = str(tmp_path / "elsewhere")
    assert grade() == "PASS"  # the transcript records no directory yet
    transcript.write_text(json.dumps({"type": "user", "cwd": str(project.resolve())}) + "\n")
    assert grade() == "WARN"
    env["PWD"] = str(project / "server")
    drop_ins = tmp_path / "managed" / "managed-settings.d"
    drop_ins.mkdir(parents=True)
    (drop_ins / "10-loom.json").write_text(json.dumps(on))
    assert grade() == "PASS"
    (drop_ins / ".30-hidden.json").write_text(json.dumps(off))
    assert grade() == "PASS"  # a hidden drop-in is skipped
    (drop_ins / "20-off.json").write_text(json.dumps(off))
    assert grade() == "WARN"  # a later drop-in wins
    (drop_ins / "20-off.json").unlink()
    mdm = tmp_path / "mdm" / "com.anthropic.claudecode.plist"
    mdm.parent.mkdir()
    mdm.write_text("<plist><dict><key>env</key></dict")
    assert grade() == "PASS"  # a malformed profile is not a source
    mdm.write_bytes(plistlib.dumps({"managedSourcesBehavior": "first-wins"}))
    assert grade() == "PASS"  # a profile with only control keys is not a source
    mdm.write_bytes(plistlib.dumps(off))
    assert grade() == "WARN"  # the profile outranks the files
    user_mdm = (
        tmp_path / "mdm" / pwd.getpwuid(os.getuid()).pw_name / "com.anthropic.claudecode.plist"
    )
    user_mdm.parent.mkdir()
    user_mdm.write_bytes(plistlib.dumps(on))
    assert grade() == "PASS"  # the user's profile wins over the machine's
    remote = home / ".claude" / "remote-settings.json"
    remote.write_text(json.dumps(off))
    assert grade() == "WARN"  # the server-managed settings outrank the profiles
    # The top source decides how admin sources combine.
    user_mdm.unlink()
    mdm.write_bytes(plistlib.dumps(on))
    other = {"enabledPlugins": {"other@x": True}}
    remote.write_text(json.dumps({**other, "managedSourcesBehavior": "first-wins"}))
    assert grade() == "WARN"  # only the server-managed settings apply: the project's off
    remote.write_text(json.dumps(other))
    assert grade() == "WARN"  # without managedSourcesBehavior, first-wins
    remote.write_text(json.dumps({**other, "managedSourcesBehavior": "merge"}))
    assert grade() == "PASS"  # every admin source applies: the profile turns it on
    remote.write_text(json.dumps({**off, "managedSourcesBehavior": "merge"}))
    assert grade() == "WARN"  # merged, the server-managed off wins over the profile's on
    remote.write_text(json.dumps({"managedSourcesBehavior": "merge"}))
    mdm.write_bytes(plistlib.dumps(other))
    assert grade() == "PASS"  # a top source of control keys still decides: the files' on
    # Windows: HKLM ranks with the profiles; HKCU applies only alone.
    remote.unlink()
    mdm.unlink()
    policies: dict[str, dict[str, Any]] = {"HKLM": off}
    monkeypatch.setattr(
        dc, "_windows_policy", lambda hive: (hive, policies[hive]) if hive in policies else None
    )
    assert grade() == "WARN"  # HKLM outranks the files
    policies = {"HKCU": off}
    assert grade() == "PASS"  # the managed files set a key, so HKCU does not apply
    shutil.rmtree(tmp_path / "managed")
    (project / ".claude" / "settings.json").write_text(json.dumps(on))
    assert grade() == "WARN"  # no admin source sets a key: HKCU applies
    (tmp_path / "managed").mkdir()
    control_only = {"managedSourcesBehavior": "first-wins"}
    (tmp_path / "managed" / "managed-settings.json").write_text(json.dumps(control_only))
    assert grade() == "WARN"  # control keys are no policy: HKCU still applies


def test_client_checks_include_native_memory(tmp_path: Path) -> None:
    """The last lines: the native memory beside Loom, PASS, for each client
    installed on the machine, in the words loom-status prints."""
    home = tmp_path / "home"
    project = tmp_path / "app"
    memory = home / ".claude" / "projects" / dc._claude_project_folder(project) / "memory"
    memory.mkdir(parents=True)
    project.mkdir()
    (memory / "build_flags.md").write_text("x")
    get_json, post_json, _ = _http()
    env = {"LOOM_BASE_URL": "https://loom.test", "LOOM_API_KEY": TOKEN, "PWD": str(project)}
    checks = dc.client_checks(
        _args(), get_json=get_json, post_json=post_json, home=home, env=env, tmp=tmp_path, now=NOW
    )
    assert checks[-1] == (
        "client:claude-code:native-memory",
        "PASS",
        f"Claude Code auto memory is on for this project: 1 note in ~/{memory.relative_to(home)}"
        " (decided by default); Loom works beside it",
    )
    assert not any(name == "client:codex:native-memory" for name, _, _ in checks)


def test_claude_config_dir_moves_the_settings_the_record_and_claude_json(tmp_path: Path) -> None:
    """CLAUDE_CONFIG_DIR replaces ~/.claude for settings.json and the plugin
    record, and holds .claude.json."""
    home, config = tmp_path / "home", tmp_path / "config"
    (home / ".claude").mkdir(parents=True)
    (config / "plugins").mkdir(parents=True)
    install = [{"scope": "user", "installPath": str(tmp_path / "p")}]
    (config / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": {"clickhouse-loom@loom": install}})
    )
    get_json, post_json, _ = _http()
    env = {"LOOM_BASE_URL": "https://loom.test", "LOOM_API_KEY": TOKEN, "PWD": str(tmp_path)}

    def details() -> dict[str, str]:
        checks = dc.client_checks(
            _args(),
            get_json=get_json,
            post_json=post_json,
            home=home,
            env=env,
            tmp=tmp_path,
            now=NOW,
        )
        return {name: f"{grade} {line}" for name, grade, line in checks}

    assert details()["client:claude-code:plugin"].startswith("WARN")  # ~/.claude has no record
    env["CLAUDE_CONFIG_DIR"] = str(config)
    assert details()["client:claude-code:plugin"].startswith("PASS")
    (config / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"clickhouse-loom@loom": False}})
    )
    assert details()["client:claude-code:plugin"].startswith("WARN")
    assert str(config / ".claude.json") in details()["client:claude-code:mcp"]
    # The server-managed settings are cached there too.
    (config / "settings.json").write_text("{}")
    assert details()["client:claude-code:plugin"].startswith("PASS")
    (config / "remote-settings.json").write_text(
        json.dumps({"enabledPlugins": {"clickhouse-loom@loom": False}})
    )
    assert details()["client:claude-code:plugin"].startswith("WARN")


@pytest.mark.parametrize(
    ("name", "tail"),
    [
        (b"r\x80po", "-r-po"),
        (b"r\xe2\x82po", "-r-po"),
        (b"r\xf0\x9f\x98po", "-r-po"),
        (b"r\x80\x80po", "-r--po"),
    ],
)
def test_a_start_dir_name_that_is_not_utf8_is_found(tmp_path: Path, name: bytes, tail: str) -> None:
    """Claude Code reads a name that is not UTF-8 with one U+FFFD, so one `-`,
    per stray byte or cut-off sequence."""
    home = tmp_path / "home"
    start = Path(os.fsdecode(os.fsencode(tmp_path.resolve()) + b"/" + name))
    folder = re.sub(r"[^A-Za-z0-9]", "-", str(tmp_path.resolve())) + tail
    (home / ".claude" / "projects" / folder).mkdir(parents=True)
    (home / ".claude" / "projects" / folder / "s-1.jsonl").write_text("")
    env = {"PWD": str(start / "sub"), "CLAUDE_CODE_SESSION_ID": "s-1"}
    assert dc._claude_start_dir(home, env) == start


def test_client_checks_name_an_override_in_the_directory_they_run_in(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude" / "settings.local.json").write_text(
        json.dumps({"env": {"LOOM_HOOK_TIMEOUT_MS": "8000"}})
    )
    get_json, post_json, _ = _http()
    env = {"LOOM_BASE_URL": "https://loom.test", "LOOM_API_KEY": TOKEN, "PWD": str(project)}
    checks = dc.client_checks(
        _args(),
        get_json=get_json,
        post_json=post_json,
        home=tmp_path,
        env=env,
        tmp=tmp_path,
        now=NOW,
    )
    assert str(project / ".claude" / "settings.local.json") in _detail(
        checks, "client:hook-override"
    )


def test_codex_wiring_is_read_from_config_toml_and_the_plugin_cache(tmp_path: Path) -> None:
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "config.toml").write_text(
        '[mcp_servers.loom]\nurl = "https://loom.test/mcp?toolset=coding"\nbearer_token_env_var = "LOOM_API_KEY"\n'
    )
    checks = dc.codex_checks(tmp_path, "https://loom.test")
    g = _grades(checks)
    assert g["client:codex:mcp"] == "PASS"
    assert g["client:codex:plugin"] == "WARN" and _detail(checks, "client:codex:plugin").endswith(
        "Fix: `codex plugin marketplace add ClickHouse/loom && codex plugin add loom@loom`."
    )
    (tmp_path / ".codex" / "config.toml").write_text(
        '[plugins."loom@loom"]\nenabled = true\n'
        '[mcp_servers.loom]\nurl = "https://loom.test/mcp?toolset=coding"\n'
    )
    # another marketplace's copy is not the one the skills and the header helper read
    (tmp_path / ".codex" / "plugins" / "cache" / "zz-old" / "loom" / "0.8.0").mkdir(parents=True)
    assert _grades(dc.codex_checks(tmp_path, "https://loom.test"))["client:codex:plugin"] == "WARN"
    (tmp_path / ".codex" / "plugins" / "cache" / "loom" / "loom" / "0.9.38").mkdir(parents=True)
    assert _grades(dc.codex_checks(tmp_path, "https://loom.test"))["client:codex:plugin"] == "PASS"
    config = tmp_path / ".codex" / "config.toml"
    config.write_text("")
    # The plugin from ClickHouse/loom uses http://localhost:7777, so only there is it a fix.
    assert _detail(dc.codex_checks(tmp_path, "http://localhost:7777"), "client:codex:mcp").endswith(
        "Fix: `codex plugin marketplace add ClickHouse/loom && codex plugin add loom@loom`, or "
        "configure [mcp_servers.loom] for http://localhost:7777."
    )
    assert _detail(dc.codex_checks(tmp_path, "https://loom.test"), "client:codex:mcp").endswith(
        "Fix: configure [mcp_servers.loom] for https://loom.test."
    )
    # A `loom` marketplace already added may be a deployment's own, with its URL.
    config.write_text('[marketplaces.loom]\nsource = "example/loom"\n')
    assert _detail(dc.codex_checks(tmp_path, "https://loom.test"), "client:codex:mcp").endswith(
        "Fix: `codex plugin add loom@loom`, or configure [mcp_servers.loom] for https://loom.test."
    )
    # A local clone as the source: its plugin's URL is unknown, so the add is offered.
    config.write_text('[marketplaces.loom]\nsource_type = "local"\nsource = "/src/loom"\n')
    assert "Fix: `codex plugin add loom@loom`, or" in _detail(
        dc.codex_checks(tmp_path, "https://loom.test"), "client:codex:mcp"
    )
    # A name that only contains ClickHouse/loom is another marketplace.
    config.write_text(
        '[marketplaces.loom]\nsource = "https://github.com/ClickHouse/loom-deploy.git"\n'
    )
    assert "Fix: `codex plugin add loom@loom`, or" in _detail(
        dc.codex_checks(tmp_path, "https://loom.test"), "client:codex:mcp"
    )
    # ClickHouse/loom's, as given or as Codex records it, brings http://localhost:7777.
    for source in ("ClickHouse/loom", "https://github.com/ClickHouse/loom.git"):
        config.write_text(f'[marketplaces.loom]\nsource_type = "git"\nsource = "{source}"\n')
        assert _detail(dc.codex_checks(tmp_path, "https://loom.test"), "client:codex:mcp").endswith(
            "Fix: configure [mcp_servers.loom] for https://loom.test."
        ), source
        assert _detail(
            dc.codex_checks(tmp_path, "http://localhost:7777"), "client:codex:mcp"
        ).endswith(
            "Fix: `codex plugin add loom@loom`, or configure [mcp_servers.loom] for "
            "http://localhost:7777."
        ), source


def test_codex_plugin_mcp_mount_is_checked_without_redundant_user_entry(tmp_path: Path) -> None:
    codex = tmp_path / ".codex"
    plugin = codex / "plugins" / "cache" / "loom" / "loom" / "0.9.38"
    plugin.mkdir(parents=True)
    (plugin / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "loom": {
                        "type": "http",
                        "url": "https://loom.test/mcp?toolset=coding",
                        "http_headers_helper": "node helper.mjs",
                    }
                }
            }
        )
    )
    old = plugin.parent / "0.9.9"
    old.mkdir()
    (old / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "loom": {
                        "url": "https://old.test/mcp",
                    }
                }
            }
        )
    )
    config = codex / "config.toml"
    config.write_text('[plugins."loom@loom"]\nenabled = true\n')
    checks = dc.codex_checks(tmp_path, "https://loom.test")
    assert _grades(checks)["client:codex:mcp"] == "PASS"
    assert "plugin" in _detail(checks, "client:codex:mcp")

    config.write_text('[plugins."loom@loom"]\nenabled = false\n')
    checks = dc.codex_checks(tmp_path, "https://loom.test")
    assert _grades(checks)["client:codex:mcp"] == "WARN"
    assert _grades(checks)["client:codex:plugin"] == "WARN"
    # The add brings ClickHouse/loom's plugin, at http://localhost:7777, whatever the
    # cache holds, so it is no fix for loom.test.
    assert _detail(checks, "client:codex:mcp").endswith(
        "Fix: configure [mcp_servers.loom] for https://loom.test."
    )
    # A cached copy outlives `codex plugin marketplace remove`: the step stays.
    assert _detail(checks, "client:codex:plugin").endswith(
        "Fix: `codex plugin marketplace add ClickHouse/loom && codex plugin add loom@loom`."
    )
    # A config tomllib cannot read is one warning: Codex reads TOML 1.1 too, so the
    # file may still work, and nothing else here can be judged.
    config.write_text('[mcp_servers.loom]\nurl = "https://loom.test/mcp"\n[marketplaces.loom\n')
    broken = dc.codex_checks(tmp_path, "https://loom.test")
    assert _grades(broken) == {"client:codex:config": "WARN"}
    assert "checks are skipped" in _detail(broken, "client:codex:config")
    # With the marketplace added, the plugin add alone turns the plugin on.
    for header in ("[marketplaces.loom]", '  [marketplaces."loom"]'):
        config.write_text(
            f'{header}\nsource = "ClickHouse/loom"\n[plugins."loom@loom"]\nenabled = false\n'
        )
        checks = dc.codex_checks(tmp_path, "https://loom.test")
        assert _detail(checks, "client:codex:plugin").endswith(
            "Fix: `codex plugin add loom@loom`."
        ), header

    # Codex replaces the bundled entry whole when the user configures loom.
    config.write_text(
        '[plugins."loom@loom"]\nenabled = true\n'
        '[mcp_servers.loom]\nurl = "https://other.test/mcp"\n'
    )
    assert _grades(dc.codex_checks(tmp_path, "https://loom.test"))["client:codex:mcp"] == "WARN"
    # The plugin serves loom.test, so a manual entry turned off beside it is harmless.
    config.write_text(
        '[plugins."loom@loom"]\nenabled = true\n'
        '[mcp_servers.loom-prod]\nurl = "https://loom.test/mcp"\nenabled = false\n'
    )
    assert _grades(dc.codex_checks(tmp_path, "https://loom.test"))["client:codex:mcp"] == "PASS"
    # Where the plugin is elsewhere, turning that entry on would run it beside the
    # plugin's: the fix is the `loom` override, which replaces the plugin's entry.
    config.write_text(
        '[plugins."loom@loom"]\nenabled = true\n'
        '[mcp_servers.loom-prod]\nurl = "https://elsewhere.test/mcp"\nenabled = false\n'
    )
    assert _detail(
        dc.codex_checks(tmp_path, "https://elsewhere.test"), "client:codex:mcp"
    ).endswith("Fix: configure [mcp_servers.loom] for https://elsewhere.test.")
    # A disabled `loom` itself replaces the plugin's entry, so turning it on is the fix,
    # even listed after another disabled name for the same server.
    config.write_text(
        '[plugins."loom@loom"]\nenabled = true\n'
        '[mcp_servers.loom-prod]\nurl = "https://elsewhere.test/mcp"\nenabled = false\n'
        '[mcp_servers.loom]\nurl = "https://elsewhere.test/mcp"\nenabled = false\n'
    )
    detail = _detail(dc.codex_checks(tmp_path, "https://elsewhere.test"), "client:codex:mcp")
    assert detail.startswith(
        "[mcp_servers.loom] in ~/.codex/config.toml points at https://elsewhere.test"
    )
    assert detail.endswith("Fix: set `enabled = true` or delete the `enabled` key.")
    config.write_text(
        '[plugins."loom@loom"]\nenabled = true\n'
        '[mcp_servers.loom]\nurl = "https://other.test/mcp"\n'
    )
    # The entry points elsewhere, so the entry is the fix.
    assert _detail(dc.codex_checks(tmp_path, "https://loom.test"), "client:codex:mcp").endswith(
        "Fix: configure [mcp_servers.loom] for https://loom.test."
    )
    # At http://localhost:7777 the add would reach, so each case below loses it to
    # one guard alone. An override with the plugin off: Codex replaces its entry.
    config.write_text(
        '[plugins."loom@loom"]\nenabled = false\n'
        '[mcp_servers.loom]\nurl = "https://other.test/mcp"\n'
    )
    local = "http://localhost:7777"
    assert _detail(dc.codex_checks(tmp_path, local), "client:codex:mcp").endswith(
        f"Fix: configure [mcp_servers.loom] for {local}."
    )
    # The plugin is there and on (its copy points at loom.test), so its URL is wrong.
    config.write_text('[plugins."loom@loom"]\nenabled = true\n')
    assert _detail(dc.codex_checks(tmp_path, local), "client:codex:mcp").endswith(
        f"Fix: configure [mcp_servers.loom] for {local}."
    )


def test_claude_code_registration_token_is_probed(tmp_path: Path) -> None:
    """The bearer Claude Code itself sends — the one a
    'failed to connect' comes from — is checked, not only the hooks' token."""
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "loom-team": {
                        "type": "http",
                        "url": "https://loom.test/mcp",
                        "headers": {"Authorization": f"Bearer {TOKEN}"},
                    }
                }
            }
        )
    )
    _, rejected, _ = _http(
        mine=(401, {"detail": {"code": "AUTH_INVALID", "message": "kid unknown"}})
    )
    checks = dc.claude_code_checks(tmp_path, "https://loom.test", post_json=rejected, now=NOW)
    g = _grades(checks)
    assert g["client:claude-code:mcp-token"] == "FAIL"
    d = _detail(checks, "client:claude-code:mcp-token")
    assert (
        "~/.claude.json mcpServers.loom-team" in d
        and "kid unknown" in d
        and "failed to connect" in d
    )
    assert "`claude mcp remove loom-team -s user` then" in d
    _, accepted, _ = _http()
    ok = dc.claude_code_checks(tmp_path, "https://loom.test", post_json=accepted, now=NOW)
    assert _grades(ok)["client:claude-code:mcp-token"] == "PASS"
    assert "bob" in _detail(ok, "client:claude-code:mcp-token")
    # a helper-driven or OAuth entry has no static bearer: a note, not a failure
    (tmp_path / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "loom": {"type": "http", "url": "https://loom.test/mcp", "headersHelper": "x"}
                }
            }
        )
    )
    note = dc.claude_code_checks(tmp_path, "https://loom.test", post_json=accepted, now=NOW)
    assert _grades(note)["client:claude-code:mcp-token"] == "PASS" and "headersHelper" in _detail(
        note, "client:claude-code:mcp-token"
    )
    # an expired bearer fails without a network call
    (tmp_path / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "loom": {
                        "url": "https://loom.test/mcp",
                        "headers": {
                            "Authorization": "Bearer " + _jwt(sub="a", org="o", exp=NOW - 10)
                        },
                    }
                }
            }
        )
    )
    exp = dc.claude_code_checks(tmp_path, "https://loom.test", post_json=None, now=NOW)
    assert _grades(exp)["client:claude-code:mcp-token"] == "FAIL" and "expired" in _detail(
        exp, "client:claude-code:mcp-token"
    )


def test_codex_registration_env_var_is_checked_and_probed(tmp_path: Path) -> None:
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "config.toml").write_text(
        '[mcp_servers.loom]\nurl = "https://loom.test/mcp?toolset=coding"\nbearer_token_env_var = "LOOM_API_KEY"\n'
    )
    _, accepted, _ = _http()
    missing = dc.codex_checks(tmp_path, "https://loom.test", env={}, post_json=accepted, now=NOW)
    assert _grades(missing)["client:codex:mcp-token"] == "FAIL"
    assert "$LOOM_API_KEY" in _detail(
        missing, "client:codex:mcp-token"
    ) and "export LOOM_API_KEY" in _detail(missing, "client:codex:mcp-token")
    present = dc.codex_checks(
        tmp_path, "https://loom.test", env={"LOOM_API_KEY": TOKEN}, post_json=accepted, now=NOW
    )
    assert _grades(present)["client:codex:mcp-token"] == "PASS"
    _, rejected, _ = _http(mine=(401, {"detail": {"message": "expired"}}))
    bad = dc.codex_checks(
        tmp_path, "https://loom.test", env={"LOOM_API_KEY": TOKEN}, post_json=rejected, now=NOW
    )
    assert _grades(bad)["client:codex:mcp-token"] == "FAIL" and "re-export LOOM_API_KEY" in _detail(
        bad, "client:codex:mcp-token"
    )
    # an entry without bearer_token_env_var (OAuth) adds no token line
    (tmp_path / ".codex" / "config.toml").write_text(
        '[mcp_servers.loom]\nurl = "https://loom.test/mcp"\n'
    )
    none = dc.codex_checks(tmp_path, "https://loom.test", env={}, post_json=accepted, now=NOW)
    assert "client:codex:mcp-token" not in _grades(none)
    # An entry marked `enabled = false` is one Codex does not start.
    (tmp_path / ".codex" / "config.toml").write_text(
        '[mcp_servers.loom]\nurl = "https://loom.test/mcp"\nenabled = false\n'
        'bearer_token_env_var = "LOOM_API_KEY"\n'
    )
    off = dc.codex_checks(tmp_path, "https://loom.test", env={}, post_json=accepted, now=NOW)
    assert _grades(off)["client:codex:mcp"] == "WARN"
    assert _detail(off, "client:codex:mcp").endswith(
        "[mcp_servers.loom] in ~/.codex/config.toml points at https://loom.test but is "
        "marked `enabled = false`, so Codex does not start it. Fix: set `enabled = true` or "
        "delete the `enabled` key."
    )
    assert "client:codex:mcp-token" not in _grades(off)
    # With no plugin, any name turned off is the one to turn on.
    (tmp_path / ".codex" / "config.toml").write_text(
        '[mcp_servers.loom-prod]\nurl = "https://loom.test/mcp"\nenabled = false\n'
    )
    assert _detail(dc.codex_checks(tmp_path, "https://loom.test"), "client:codex:mcp").startswith(
        "[mcp_servers.loom-prod] in ~/.codex/config.toml points at https://loom.test but is "
        "marked `enabled = false`"
    )
    # Another server's entry first: the one that reaches this server is read,
    # with its own bearer variable.
    (tmp_path / ".codex" / "config.toml").write_text(
        '[mcp_servers.github]\nurl = "https://api.github.test/mcp"\n'
        'bearer_token_env_var = "GITHUB_PAT"\n'
        '[mcp_servers.loom]\nurl = "https://loom.test/mcp"\nbearer_token_env_var = "LOOM_API_KEY"\n'
    )
    both = dc.codex_checks(tmp_path, "https://loom.test", env={}, post_json=accepted, now=NOW)
    assert _grades(both)["client:codex:mcp"] == "PASS"
    assert _detail(both, "client:codex:mcp").startswith("[mcp_servers.loom] ")
    assert "$LOOM_API_KEY" in _detail(both, "client:codex:mcp-token")


_CODEX_REFUSED = (
    f"the token from $LOOM_API_KEY (named by ~/.codex/config.toml) {NOT_HEADER_TEXT}. Fix: "
    "re-export LOOM_API_KEY with a fresh token (`loom mint-token --save` prints one)."
)


@pytest.mark.parametrize("flag", [None, TOKEN], ids=["no flag", "a good --token"])
def test_a_codex_bearer_a_header_cannot_carry_fails_its_line_and_is_presented_to_no_one(
    tmp_path: Path, flag: str | None
) -> None:
    """Fails when the Codex registration check hands a request the token of the variable
    its entry names while that token holds a character outside printable ASCII, also
    beside a `--token` that is sent; grades it other than FAIL with the line that names
    the variable; drops the token line; or holds a part of the token in a line."""
    token, head, claims = _refused_token()
    _codex_entry(tmp_path)
    get_json, post_json, presented = _presenting()
    checks = dc.client_checks(
        _args(token=flag),
        get_json=get_json,
        post_json=post_json,
        home=tmp_path,
        env={"LOOM_API_KEY": token},
        tmp=tmp_path,
        now=NOW,
    )
    g = _grades(checks)
    assert g["client:token"] == ("PASS" if flag else "FAIL")
    assert (g["client:codex:mcp-token"], _detail(checks, "client:codex:mcp-token")) == (
        "FAIL",
        _CODEX_REFUSED,
    )
    assert presented and set(presented) <= {"", flag or ""}
    assert _no_token_part(checks, head, claims)


def _refused_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a check opened a connection")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)


def _doctor_with_a_refused_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, str, str]:
    """The `doctor` module set to run its client checks as the command does, with the
    command's own `post_op` building any request, in a home with a Codex entry and a
    `LOOM_API_KEY` a header cannot carry: the server answers health and every
    connection is refused. Answers the module and the token's first two parts."""
    from server.cli import doctor

    home = empty_home(monkeypatch, tmp_path)
    token, head, claims = _refused_token()
    _codex_entry(home)
    health = (200, {"status": "ok", "build_commit": "abcdef1234", "problems": []})
    monkeypatch.setattr(_client, "get_json", lambda url, token, timeout=5.0: health)
    _refused_connections(monkeypatch)
    checks = dc.client_checks
    env = {"LOOM_API_KEY": token}
    monkeypatch.setattr(
        dc,
        "client_checks",
        lambda args, **sends: checks(args, home=home, env=env, tmp=home, now=NOW, **sends),
    )
    return doctor, head, claims


_EVERY_CLIENT_LINE = {
    "client:server",
    "client:token",
    "client:auth",
    "client:namespace",
    "client:recording",
    "client:reads",
    "client:codex:mcp",
    "client:codex:mcp-token",
    "client:flush",
    "client:write-spool",
    "client:session-state",
}


def test_the_client_report_holds_every_check_beside_a_codex_bearer_a_header_cannot_carry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the client checks of `loom doctor`, sent with the command's own
    request function, answer one line in place of the report, lose the token line or the
    Codex line, open a connection, or hold a part of the token in a line."""
    doctor, head, claims = _doctor_with_a_refused_key(tmp_path, monkeypatch)
    checks = doctor._client_checks(_args())
    g = _grades(checks)
    assert _EVERY_CLIENT_LINE <= set(g) and "client" not in g
    assert (g["client:token"], g["client:codex:mcp-token"]) == ("FAIL", "FAIL")
    assert _detail(checks, "client:codex:mcp-token") == _CODEX_REFUSED
    assert _no_token_part(checks, head, claims)


def test_a_static_bearer_a_header_cannot_carry_fails_its_line_and_is_not_sent(
    tmp_path: Path,
) -> None:
    """Fails when the check of a static bearer read from another program's entry hands a
    request one that holds a character outside printable ASCII, grades it other than
    FAIL with the line that names the entry, or holds a part of it in the line."""
    head, claims, _signature = TOKEN.split(".")
    bearer = f"{head}.{claims}.sk-made\u00e9up-key"
    entry = {"url": "https://loom.test/mcp", "headers": {"Authorization": f"Bearer {bearer}"}}
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"loom": entry}}))
    get_json, post_json, presented = _presenting()
    checks = dc.claude_code_checks(tmp_path, "https://loom.test", post_json=post_json, now=NOW)
    detail = _detail(checks, "client:claude-code:mcp-token")
    assert _grades(checks)["client:claude-code:mcp-token"] == "FAIL"
    assert detail.startswith(
        f"the token from ~/.claude.json mcpServers.loom {NOT_HEADER_TEXT}. Fix: `claude mcp remove"
    )
    assert presented == []
    assert _no_token_part(checks, head, claims)


def test_the_code_access_check_skips_a_credential_a_header_cannot_carry() -> None:
    """Fails when the code access check posts with a credential that holds a character
    outside printable ASCII, or skips the credential beside it."""
    head, claims, _signature = TOKEN.split(".")
    bearer = f"{head}.{claims}.sk-made\u00e9up-key"
    get_json, post_json, presented = _presenting()
    credentials = [("user-scope 'loom'", bearer), ("plugin/hooks", TOKEN)]
    dc.code_access_check("acme/app", "https://loom.test", credentials, post_json)
    assert presented == [TOKEN]


@pytest.mark.parametrize("as_json", [True, False], ids=["--json", "the table"])
def test_the_doctor_command_exits_one_and_prints_every_client_check_beside_a_refused_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, as_json: bool
) -> None:
    """Fails when `loom doctor --client`, given a `LOOM_API_KEY` a header cannot carry,
    exits other than 1, prints one line in place of its client checks, leaves the token
    line out of the table or of either list of the JSON form, or prints a part of the
    token."""
    doctor, head, claims = _doctor_with_a_refused_key(tmp_path, monkeypatch)
    monkeypatch.setattr(doctor, "_run_doctor_checks", lambda *_: [("python", "PASS", "3.12")])
    monkeypatch.setattr(doctor, "_doctor_problems", lambda: [])
    line = f"the token from LOOM_API_KEY {NOT_HEADER_TEXT}. Fix: re-copy it."
    args = argparse.Namespace(json=as_json, client=True, server_url=None, token=None)
    assert doctor._cmd_doctor(args) == 1
    out = capsys.readouterr().out
    assert no_part(out) and head not in out and claims not in out
    if as_json:
        report = json.loads(out)
        assert report["ok"] is False
        for listed in (report["checks"], report["client_checks"]):
            assert _EVERY_CLIENT_LINE <= {c["name"] for c in listed}
            assert {"name": "client:token", "grade": "FAIL", "detail": line} in listed
    else:
        table = [row for row in out.splitlines() if row.startswith("  [")]
        assert all(any(f"  {name}  " in row for row in table) for name in _EVERY_CLIENT_LINE)
        assert any(row.startswith("  [FAIL]  client:token ") and line in row for row in table)


def test_stranded_flush_jobs_are_a_warning_with_the_cause(tmp_path: Path) -> None:
    now_ms = int(NOW * 1000)
    (tmp_path / f"loom-flush-{now_ms - 2_000_000}-1.json").write_text("{}")  # 33 min old
    (tmp_path / f"loom-record-Stop-{now_ms - 2_000_000}-1.json").write_text("{}")  # a payload
    (tmp_path / f"loom-flush-{now_ms - 1000}-2.json").write_text("{}")  # in flight
    (tmp_path / "unrelated.json").write_text("{}")
    name, grade, detail = dc.flush_check(tmp_path, NOW)
    assert grade == "WARN" and "2 capture job" in detail and "fail open" in detail
    (tmp_path / f"loom-flush-{now_ms - 2_000_000}-1.json").unlink()
    (tmp_path / f"loom-record-Stop-{now_ms - 2_000_000}-1.json").unlink()
    name, grade, detail = dc.flush_check(tmp_path, NOW)
    assert grade == "PASS" and "1 in flight" in detail


# ---- the write spool ----------------------------------------------------------------

SPOOL_SECRET = "test-spool-private-text"
SPOOL_KEY = "6f1c2d3e-0000-4000-8000-00000000abcd"


def _spool_line(age_s: float, **fields: Any) -> str:
    line = {
        "v": 1,
        "ts_ms": int((NOW - age_s) * 1000),
        "srv": "http://127.0.0.1:7777",
        "tid": "t",
        "op": "observe.record",
        "key": SPOOL_KEY,
        "session_id": "s1",
        "headers": {"x-request-id": "loomhook-1"},
        "body": {"text": SPOOL_SECRET},
        **fields,
    }
    return json.dumps(line) + "\n"


def _spool(
    tmp: Path, *ages: float, name: str = "loom-write-spool-0123456789ab.writes.jsonl"
) -> None:
    # One key a line: a key held twice is one write.
    (tmp / name).write_text(
        "".join(_spool_line(a, key=f"{SPOOL_KEY}-{name}-{i}") for i, a in enumerate(ages))
    )


def _drops(tmp: Path, age_s: float = 60, **counts: int) -> None:
    """A drop count file; `age_s` is the age of every reason's last drop."""
    ts = int((NOW - age_s) * 1000)
    (tmp / "loom-write-spool-0123456789ab.drops.json").write_text(
        json.dumps({key: {"n": n, "ts": ts} for key, n in counts.items()})
    )


def test_write_spool_check_passes_with_nothing_waiting(tmp_path: Path) -> None:
    name, grade, detail = dc.write_spool_check(tmp_path, NOW)
    assert (name, grade) == ("client:write-spool", "PASS")
    assert detail == f"no writes waiting for the server in {tmp_path}"
    _drops(tmp_path, evicted=0)
    assert dc.write_spool_check(tmp_path, NOW)[1] == "PASS"


def test_write_spool_check_counts_writes_waiting_under_an_hour(tmp_path: Path) -> None:
    _spool(tmp_path, 120, 600, 1500)
    # A claim a replayer holds counts too.
    _spool(tmp_path, 30, name="loom-write-spool-claim-ba9876543210.writes.jsonl")
    name, grade, detail = dc.write_spool_check(tmp_path, NOW)
    assert grade == "PASS"
    assert "4 writes waiting for the server (oldest 25 min)" in detail
    for claim in tmp_path.glob("loom-write-spool-claim-*"):
        claim.unlink()
    _spool(tmp_path, 30)
    one = dc.write_spool_check(tmp_path, NOW)[2]
    assert one == (
        "1 write waiting for the server (oldest 0 min); the hooks post it again once the server "
        "answers, if the token that wrote it is still the one in use; a write of another token "
        "expires after 24 h"
    )
    _spool(tmp_path, 30, 60)
    two = dc.write_spool_check(tmp_path, NOW)[2]
    assert "if the token that wrote them is still the one in use" in two


def test_write_spool_check_counts_a_key_held_twice_once(tmp_path: Path) -> None:
    """A re-append after a claim moved the file leaves one write on two lines, or in the
    spool and in a claim; the oldest line still sets the age."""
    spool = tmp_path / "loom-write-spool-0123456789ab.writes.jsonl"
    spool.write_text(_spool_line(120) + _spool_line(30) + _spool_line(60, key="other"))
    (tmp_path / "loom-write-spool-claim-ba9876543210.writes.jsonl").write_text(_spool_line(30))
    detail = dc.write_spool_check(tmp_path, NOW)[2]
    assert detail.startswith("2 writes waiting for the server (oldest 2 min)")


@pytest.mark.parametrize(
    "bad",
    [
        {"key": {"not": "text"}},
        {"key": ""},
        {"tid": ""},
        {"op": ""},
        {"srv": ""},
        {"ts_ms": float("inf")},
        {"ts_ms": float("nan")},
        {"ts_ms": 10**400},
    ],
)
def test_write_spool_check_leaves_out_a_line_the_hooks_never_replay(
    tmp_path: Path, bad: dict[str, Any]
) -> None:
    _spool(tmp_path, 60)
    spool = tmp_path / "loom-write-spool-ba9876543210.writes.jsonl"
    spool.write_text(_spool_line(30, **bad))
    assert dc.write_spool_check(tmp_path, NOW)[2].startswith("1 write waiting")


def test_write_spool_check_warns_when_the_oldest_waits_over_an_hour(tmp_path: Path) -> None:
    _spool(tmp_path, 60, 2 * 3600 + 60)
    name, grade, detail = dc.write_spool_check(tmp_path, NOW)
    assert (name, grade) == ("client:write-spool", "WARN")
    assert detail.startswith("2 writes waiting for the server (oldest 2.0 h).")
    assert "Fix:" in detail and "dropped" not in detail
    assert detail.endswith(
        "the hooks post a waiting write again once the server answers, if the token that wrote "
        "it is still the one in use; a write of another token expires after 24 h."
    )


def test_write_spool_check_warns_on_drops_and_names_each_reason(tmp_path: Path) -> None:
    _drops(tmp_path, evicted=3, off_record=1, conflict=2)
    name, grade, detail = dc.write_spool_check(tmp_path, NOW)
    assert grade == "WARN"
    assert "6 dropped (evicted 3, conflict 2, off record 1)" in detail
    assert "waiting" not in detail and "expired" not in detail and "refused" not in detail
    _spool(tmp_path, 100)
    detail = dc.write_spool_check(tmp_path, NOW)[2]
    assert detail.startswith("1 write waiting for the server (oldest 1 min) and 6 dropped (")


def test_write_spool_check_ignores_drop_counts_older_than_a_day(tmp_path: Path) -> None:
    _drops(tmp_path, age_s=24 * 3600 + 1, refused=9)
    assert dc.write_spool_check(tmp_path, NOW)[1] == "PASS"
    assert (tmp_path / "loom-write-spool-0123456789ab.drops.json").exists(), "the doctor reads only"


def test_write_spool_check_skips_a_drop_time_no_float_holds(tmp_path: Path) -> None:
    (tmp_path / "loom-write-spool-0123456789ab.drops.json").write_text(
        json.dumps({"refused": {"n": 2, "ts": 10**400}})
    )
    assert dc.write_spool_check(tmp_path, NOW)[1] == "PASS"


def test_write_spool_check_forgets_each_reason_a_day_after_its_own_last_drop(
    tmp_path: Path,
) -> None:
    (tmp_path / "loom-write-spool-0123456789ab.drops.json").write_text(
        json.dumps(
            {
                "refused": {"n": 2, "ts": int((NOW - 25 * 3600) * 1000)},
                "off_record": {"n": 1, "ts": int((NOW - 2 * 3600) * 1000)},
            }
        )
    )
    name, grade, detail = dc.write_spool_check(tmp_path, NOW)
    assert grade == "WARN"
    assert "1 dropped (off record 1)" in detail
    assert "refused" not in detail


def test_write_spool_check_ignores_lines_older_than_a_day(tmp_path: Path) -> None:
    _spool(tmp_path, 24 * 3600 + 5, 25 * 3600)
    name, grade, detail = dc.write_spool_check(tmp_path, NOW)
    assert grade == "PASS" and detail.startswith("no writes waiting")
    _spool(tmp_path, 24 * 3600 + 5, 90)
    assert "1 write waiting for the server (oldest 1 min)" in dc.write_spool_check(tmp_path, NOW)[2]


def test_write_spool_check_counts_a_line_holding_a_unicode_line_separator(tmp_path: Path) -> None:
    """A write whose captured text holds a raw U+2028 is one line of the file: the doctor
    splits on the newline the hooks write, not on every break str.splitlines knows."""
    line = json.loads(_spool_line(2 * 3600, body={"text": "a\u2028b\u0085c"}))
    raw = json.dumps(line, ensure_ascii=False) + "\n"
    assert "\u2028" in raw and len(raw.splitlines()) == 3
    (tmp_path / "loom-write-spool-0123456789ab.writes.jsonl").write_text(raw, encoding="utf-8")
    name, grade, detail = dc.write_spool_check(tmp_path, NOW)
    assert (name, grade) == ("client:write-spool", "WARN")
    assert detail.startswith("1 write waiting for the server (oldest 2.0 h).")


def test_node_tmpdir_follows_the_rules_of_each_platform() -> None:
    node = dc._node_tmpdir
    assert node({}, windows=False) == Path("/tmp")
    assert node({"TMP": "/p/tmp", "TEMP": "/p/temp"}, windows=False) == Path("/p/tmp")
    assert node({"TMPDIR": "/p/d/", "TMP": "/p/tmp"}, windows=False) == Path("/p/d")
    assert node({"TMPDIR": "", "TEMP": "/p/temp"}, windows=False) == Path("/p/temp")
    assert node({"TMPDIR": "/"}, windows=False) == Path("/")
    win = {"TEMP": "C:\\t", "TMP": "C:\\m", "TMPDIR": "C:\\d", "SystemRoot": "C:\\Windows"}
    assert node(win, windows=True) == Path("C:\\t")
    assert node({**win, "TEMP": ""}, windows=True) == Path("C:\\m")
    assert node({"SystemRoot": "C:\\Windows", "windir": "D:\\w"}, windows=True) == Path(
        "C:\\Windows\\temp"
    )
    assert node({"windir": "D:\\w"}, windows=True) == Path("D:\\w\\temp")
    # os.environ copied to a dict on Windows holds the names in upper case.
    upper = {"SYSTEMROOT": "C:\\Windows", "WINDIR": "C:\\Windows"}
    assert node(upper, windows=True) == Path("C:\\Windows\\temp")
    assert node({"WINDIR": "D:\\w"}, windows=True) == Path("D:\\w\\temp")
    assert str(node({"TEMP": "C:\\t\\"}, windows=True)) == str(Path("C:\\t"))
    assert str(node({"TEMP": "C:\\"}, windows=True)) == str(Path("C:\\"))


def test_the_client_checks_look_for_the_spool_where_node_puts_it_with_only_tmp_set(
    tmp_path: Path,
) -> None:
    """With TMPDIR unset and TMP a private directory, `os.tmpdir()` in the hooks is TMP,
    so the doctor reads the write waiting there and not in /tmp."""
    private = tmp_path / "private"
    private.mkdir()
    _spool(private, 2 * 3600)
    get_json, post_json, _ = _http()
    checks = dc.client_checks(
        _args(),
        get_json=get_json,
        post_json=post_json,
        home=tmp_path,
        env={"LOOM_BASE_URL": "https://loom.test", "LOOM_API_KEY": TOKEN, "TMP": str(private)},
        now=NOW,
    )
    assert _grades(checks)["client:write-spool"] == "WARN"
    assert "1 write waiting for the server (oldest 2.0 h)" in _detail(checks, "client:write-spool")


def test_write_spool_check_skips_what_it_cannot_read(tmp_path: Path) -> None:
    spool = tmp_path / "loom-write-spool-0123456789ab.writes.jsonl"
    spool.write_text(
        "not json\n[1, 2]\n"
        + json.dumps({"v": 2, "ts_ms": int(NOW * 1000)})
        + "\n"
        + json.dumps({"v": 1, "ts_ms": "soon"})
        + "\n"
        + json.dumps({"v": 1})
        + "\n\xff\n"
        + _spool_line(200)
    )
    (tmp_path / "loom-write-spool-ba9876543210.writes.jsonl").write_bytes(b"\xff\xfe\x00")
    (tmp_path / "loom-write-spool-111111111111.drops.json").write_text("{not json")
    (tmp_path / "loom-write-spool-222222222222.drops.json").write_text(
        json.dumps(
            {
                "evicted": {"n": "x", "ts": int(NOW * 1000)},
                "expired": {"n": 3},
                "refused": {"n": True, "ts": int(NOW * 1000)},
                "conflict": {"n": 2, "ts": "soon"},
                "off_record": 4,
            }
        )
    )
    (tmp_path / "loom-write-spool-333333333333.drops.json").write_text("[1]")
    (tmp_path / "loom-write-spool-444444444444.writes.jsonl").mkdir()
    name, grade, detail = dc.write_spool_check(tmp_path, NOW)
    assert grade == "PASS"
    assert "1 write waiting for the server (oldest 3 min)" in detail
    assert dc.write_spool_check(tmp_path / "missing", NOW)[1] == "PASS"


def test_write_spool_check_leaves_other_files_alone(tmp_path: Path) -> None:
    for n in (
        "loom-write-spool-0123456789ab.json",
        "loom-write-spool-0123456789.writes.jsonl",
        "loom-write-spool-0123456789ab.writes.jsonl.bak",
        "loom-code-events-0123456789ab.events.jsonl",
    ):
        (tmp_path / n).write_text(_spool_line(10))
    assert dc.write_spool_check(tmp_path, NOW)[2].startswith("no writes waiting")
    real = tmp_path / "real.jsonl"
    real.write_text(_spool_line(10))
    (tmp_path / "loom-write-spool-aaaaaaaaaaaa.writes.jsonl").symlink_to(real)
    assert dc.write_spool_check(tmp_path, NOW)[2].startswith("no writes waiting")


def test_write_spool_check_never_shows_a_body_a_header_or_a_key(tmp_path: Path) -> None:
    _spool(tmp_path, 2 * 3600, 60)
    _drops(tmp_path, refused=1)
    out = " ".join(dc.write_spool_check(tmp_path, NOW))
    for private in (SPOOL_SECRET, SPOOL_KEY, "loomhook-1", "observe.record", "127.0.0.1"):
        assert private not in out


def _delete_fix(entry: Path) -> str:
    """The fix the doctor gives for a damaged session state entry: the delete, and what it
    costs, since a session with no alias reads unflagged."""
    return (
        f"Fix: delete {dc.tilde(entry)} only once no session it serves will be resumed or "
        "forked again, since such a session then starts unflagged and its hooks may send "
        "per-item content it saw."
    )


@pytest.mark.skipif(sys.platform == "win32", reason="the plugins keep no session state on Windows")
def test_session_state_that_is_not_private_fails_naming_what_it_needs(tmp_path: Path) -> None:
    """Fails when a state directory the plugins' session rule cannot keep private passes,
    or its line does not say what that costs and what the directory needs."""
    state = tmp_path / ".loom" / "session-protection" / "v1"
    name, grade, detail = dc.session_state_check(tmp_path)
    assert (name, grade) == ("client:session-state", "PASS") and "not made yet" in detail
    (state / "aliases").mkdir(parents=True)
    for directory in (state, state / "aliases"):
        directory.chmod(0o700)
    assert dc.session_state_check(tmp_path)[1:] == ("PASS", f"{dc.tilde(state)} is private to you")
    (state / "aliases").chmod(0o755)
    _name, grade, detail = dc.session_state_check(tmp_path)
    assert grade == "FAIL"
    assert detail.startswith(f"{dc.tilde(state / 'aliases')} has mode 755: ")
    assert "no primer, recall or capture" in detail and "(`chmod 700`)" in detail


@pytest.mark.skipif(sys.platform == "win32", reason="the plugins keep no session state on Windows")
def test_session_state_names_the_first_root_entry_the_hooks_read_as_damaged(
    tmp_path: Path,
) -> None:
    """Fails when a session root's directory, `state` or `root.json` that the hooks read as
    damaged passes, or the line names another entry than the first such one."""
    state = tmp_path / ".loom" / "session-protection" / "v1"
    root = state / "0b0e5f4e-1c2d-4e3f-8a9b-0c1d2e3f4a5b"
    root.mkdir(parents=True)
    for directory in (tmp_path / ".loom" / "session-protection", state, root):
        directory.chmod(0o700)
    for file, text in (
        ("state", "0\n"),
        ("root.json", json.dumps({"version": 1, "id": root.name})),
    ):
        (root / file).write_text(text)
        (root / file).chmod(0o600)
    # Not a root's name: the hooks never read it.
    (state / "notes").mkdir(mode=0o755)
    assert dc.session_state_check(tmp_path)[1] == "PASS"
    (root / "root.json").chmod(0o644)
    (root / "state").chmod(0o640)
    _name, grade, detail = dc.session_state_check(tmp_path)
    assert grade == "FAIL" and detail.startswith(f"{dc.tilde(root / 'state')} has mode 640: ")
    assert "(`chmod 600`)" in detail
    (root / "state").chmod(0o600)
    assert dc.session_state_check(tmp_path)[2].startswith(
        f"{dc.tilde(root / 'root.json')} has mode 644"
    )
    root.chmod(0o750)
    assert dc.session_state_check(tmp_path)[2].startswith(f"{dc.tilde(root)} has mode 750")


@pytest.mark.skipif(sys.platform == "win32", reason="the plugins keep no session state on Windows")
def test_session_state_names_a_record_the_hooks_cannot_parse(tmp_path: Path) -> None:
    """Fails when an alias or a `root.json` whose content the hooks read as damaged, or a
    root missing its `state` or `root.json`, passes, or the line does not name it and what
    to delete."""
    state = tmp_path / ".loom" / "session-protection" / "v1"
    aliases = state / "aliases"
    root = state / "0b0e5f4e-1c2d-4e3f-8a9b-0c1d2e3f4a5b"
    aliases.mkdir(parents=True)
    root.mkdir()
    for directory in (tmp_path / ".loom" / "session-protection", state, aliases, root):
        directory.chmod(0o700)

    def private(file: Path, text: str) -> None:
        file.write_text(text)
        file.chmod(0o600)

    manifest = root / "root.json"
    private(root / "state", "0\n")
    private(manifest, json.dumps({"version": 1, "id": root.name}))
    key = "a" * 64
    alias = aliases / f"{key}.json"
    private(alias, json.dumps({"version": 1, "identity": key, "root": root.name}))
    assert dc.session_state_check(tmp_path)[1] == "PASS"
    # Left empty by a start stopped between its create and its write.
    for text in ("", json.dumps({"version": 1, "identity": "b" * 64, "root": root.name})):
        private(alias, text)
        _name, grade, detail = dc.session_state_check(tmp_path)
        assert grade == "FAIL"
        assert detail.startswith(f"{dc.tilde(alias)} is not an alias the hooks can read: ")
        assert detail.endswith(_delete_fix(alias))
    gone = "1" * 8 + "-1111-4111-8111-" + "1" * 12
    private(alias, json.dumps({"version": 1, "identity": key, "root": gone}))
    assert dc.session_state_check(tmp_path)[2].startswith(
        f"{dc.tilde(alias)} names a root that is not there"
    )
    alias.unlink()
    for text in (
        "{}",
        json.dumps({"version": True, "id": root.name}),
        json.dumps({"version": 1, "id": gone}),
    ):
        private(manifest, text)
        _name, grade, detail = dc.session_state_check(tmp_path)
        assert grade == "FAIL"
        assert detail.startswith(f"{dc.tilde(manifest)} is not a root record the hooks can read: ")
        assert detail.endswith(_delete_fix(root))
    # Left out by a start stopped between making the root and its files.
    for file in (manifest, root / "state"):
        file.unlink()
        _name, grade, detail = dc.session_state_check(tmp_path)
        assert grade == "FAIL" and detail.startswith(f"{dc.tilde(file)} cannot be read (")
        assert detail.endswith(_delete_fix(root))


@pytest.mark.skipif(sys.platform == "win32", reason="the plugins keep no session state on Windows")
def test_session_state_names_an_entry_of_the_wrong_type_to_delete(tmp_path: Path) -> None:
    """Fails when an entry the hooks read as damaged for its type passes, or its line gives
    the mode fix, which cannot repair it, instead of what to delete: the entry, or for a
    root's `state` or `root.json`, the root."""
    state = tmp_path / ".loom" / "session-protection" / "v1"
    aliases = state / "aliases"
    root = state / "0b0e5f4e-1c2d-4e3f-8a9b-0c1d2e3f4a5b"
    root.mkdir(parents=True)
    aliases.mkdir()
    for directory in (tmp_path / ".loom" / "session-protection", state, aliases, root):
        directory.chmod(0o700)
    (root / "root.json").write_text(json.dumps({"version": 1, "id": root.name}))
    (root / "root.json").chmod(0o600)
    (root / "state").mkdir(mode=0o700)

    def fix() -> str:
        _name, grade, detail = dc.session_state_check(tmp_path)
        assert grade == "FAIL" and "chmod" not in detail
        return detail

    assert fix().startswith(f"{dc.tilde(root / 'state')} is not a regular file: ")
    assert fix().endswith(_delete_fix(root))
    (root / "state").rmdir()
    (root / "state").write_text("0\n")
    (root / "state").chmod(0o600)
    alias = aliases / f"{'a' * 64}.json"
    alias.symlink_to(root / "root.json")
    assert fix().startswith(f"{dc.tilde(alias)} is not a regular file: ")
    assert fix().endswith(_delete_fix(alias))
    alias.unlink()
    aliases.rmdir()
    aliases.write_text("")
    assert fix().startswith(f"{dc.tilde(aliases)} is not a directory: ")
    assert fix().endswith(_delete_fix(aliases))


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="no session state on Windows; root writes in any directory",
)
def test_session_state_not_made_yet_fails_where_its_parent_cannot_take_it(tmp_path: Path) -> None:
    """Fails when a state directory that is not made yet passes although the nearest
    directory that is cannot take the ones the first session makes."""
    loom = tmp_path / ".loom"
    loom.mkdir()
    loom.chmod(0o500)
    try:
        _name, grade, detail = dc.session_state_check(tmp_path)
    finally:
        loom.chmod(0o700)
    state = loom / "session-protection" / "v1"
    assert grade == "FAIL"
    assert detail.startswith(
        f"{dc.tilde(state)} cannot be made: {dc.tilde(loom)} is not a directory you can write in"
    )
    assert "no primer, recall or capture" in detail
    (loom / "session-protection").write_text("")
    assert dc.session_state_check(tmp_path)[1] == "FAIL"
    (loom / "session-protection").unlink()
    assert dc.session_state_check(tmp_path)[1] == "PASS"


# ---- the doctor carries the lines ----


def test_doctor_client_flag_appends_the_lines_and_json_carries_them(
    monkeypatch: Any, capsys: Any, tmp_path: Path
) -> None:
    from server.cli import doctor

    monkeypatch.setattr(doctor, "_run_doctor_checks", lambda *_: [("python", "PASS", "3.12")])
    monkeypatch.setattr(doctor, "_doctor_problems", lambda: [])
    monkeypatch.setattr(
        doctor,
        "_client_checks",
        lambda args: [("client:server", "FAIL", "cannot reach x. Fix: loom up")],
    )
    rc = doctor._cmd_doctor(argparse.Namespace(json=True, client=True, server_url=None, token=None))
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["ok"] is False
    assert out["client_checks"] == [
        {"name": "client:server", "grade": "FAIL", "detail": "cannot reach x. Fix: loom up"}
    ]
    assert [c["name"] for c in out["checks"]] == ["python", "client:server"]
    rc = doctor._cmd_doctor(
        argparse.Namespace(json=False, client=False, server_url=None, token=None)
    )
    assert rc == 0 and "client:" not in capsys.readouterr().out


def _server_line(code: str) -> tuple[str, str, str]:
    return (f"client:server:{code}", "WARN", f"the server's {code}. Fix: f")


def test_only_a_host_warning_or_failure_hides_the_servers_line() -> None:
    """The host's own `problem:<code>` line graded WARN or FAIL already prints the code. A
    host PASS (an `info` there) hides nothing, or the server's warning would be lost; the
    whole code is compared, since a code can hold a colon."""
    from server.cli import doctor

    host = [
        ("python", "PASS", "3.12"),
        ("problem:a", "WARN", "m"),
        ("problem:b", "FAIL", "m"),
        ("problem:c", "PASS", "m"),
        ("problem:provider_failing:gemini:embeddings", "WARN", "m"),
    ]
    server, token = ("client:server", "PASS", "ok"), ("client:token", "PASS", "ok")
    codes = ("a", "b", "c", "provider_failing:gemini:embeddings", "provider_failing:gemini", "d")
    client = [server, *(_server_line(code) for code in codes), token]
    assert doctor._without_repeated_problems(host, client) == [
        server,
        _server_line("c"),
        _server_line("provider_failing:gemini"),
        _server_line("d"),
        token,
    ]


def test_a_server_warning_the_host_list_holds_is_printed_once(
    monkeypatch: Any, capsys: Any
) -> None:
    """On the server's own host both lists hold a code such as `fake_llm`: it is printed as
    the host's line only, in the table and in both JSON lists."""
    from server.cli import doctor

    host = [
        ("problem:fake_llm", "WARN", "A fake LLM. Fix: set a provider."),
        ("problem:repo_jobs_unsandboxed", "PASS", "m"),
    ]
    monkeypatch.setattr(doctor, "_run_doctor_checks", lambda *_: list(host))
    monkeypatch.setattr(doctor, "_doctor_problems", lambda: [])
    monkeypatch.setattr(
        doctor,
        "_client_checks",
        lambda args: [
            ("client:server", "PASS", "https://loom.test"),
            _server_line("fake_llm"),
            _server_line("repo_jobs_unsandboxed"),
            _server_line("audit_writes_dropped"),
        ],
    )
    kept = {"client:server:repo_jobs_unsandboxed", "client:server:audit_writes_dropped"}
    rc = doctor._cmd_doctor(argparse.Namespace(json=True, client=True, server_url=None, token=None))
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    for listed in (out["checks"], out["client_checks"]):
        names = {c["name"] for c in listed}
        assert "client:server:fake_llm" not in names and kept <= names

    rc = doctor._cmd_doctor(
        argparse.Namespace(json=False, client=True, server_url=None, token=None)
    )
    text = capsys.readouterr().out
    assert rc == 0 and "client:server:fake_llm" not in text
    # The closing line names every warning again: count over the table's lines only.
    table = [line for line in text.splitlines() if line.startswith("  [")]
    assert len([line for line in table if "fake_llm" in line]) == 1
    assert all(any(name in line for line in table) for name in kept)


def test_client_checks_never_crash_the_doctor(monkeypatch: Any) -> None:
    from server.cli import doctor

    def boom(*a: Any, **k: Any) -> None:
        raise RuntimeError("no network")

    monkeypatch.setattr("server.cli.doctor_client.client_checks", boom)
    lines = doctor._client_checks(argparse.Namespace(server_url=None, token=None))
    assert lines[0][1] == "FAIL" and "no network" in lines[0][2]


def test_now_defaults_to_wall_clock_and_tmp_to_tmpdir(tmp_path: Path) -> None:
    get_json, post_json, _ = _http()
    checks = dc.client_checks(
        _args(),
        get_json=get_json,
        post_json=post_json,
        home=tmp_path,
        env={"TMPDIR": str(tmp_path)},
    )
    assert _grades(checks)["client:flush"] == "PASS" and str(tmp_path) in _detail(
        checks, "client:flush"
    )
    assert abs(time.time() - NOW) > 0  # the fixed NOW above is the test's, not the default


# ---- what the token reads, in the Setup page's words ----


@pytest.mark.parametrize("namespaces", [None, 7, {"code-private": True}, ["coding", 7]])
def test_reads_line_groups_repositories_and_names_the_restricted_ones_excluded(
    namespaces: object,
) -> None:
    rows = [
        {"namespace": "coding", "role": "writer", "kind": "memory"},
        {"namespace": "code-ch", "role": "viewer", "kind": "code"},
        {"namespace": "code-ch-26-8", "role": "viewer", "kind": "code"},
        {"namespace": "code-private", "role": "admin", "kind": "code"},
    ]
    repos = {
        "repos": [
            {
                "namespace": "code-ch",
                "repo": "org/ch",
                "branch": "master",
                "classification": "standard",
            },
            {
                "namespace": "code-ch-26-8",
                "repo": "org/ch",
                "branch": "26.8",
                "classification": "standard",
            },
            {
                "namespace": "code-private",
                "repo": "org/private",
                "branch": "master",
                "classification": "restricted",
            },
        ]
    }
    calls: list[str] = []

    def post_json(base_url: str, op: str, body: dict[str, Any], token: str, timeout: float):
        calls.append(op)
        assert op == "code.repos" and body == {"org": "acme", "consumer": "loom-doctor"}
        return 200, repos

    claims: dict[str, Any] = {"org": "acme"}
    if namespaces is not None:
        claims["namespaces"] = namespaces
    name, grade, detail = dc.reads_check("https://loom.test", TOKEN, claims, rows, post_json, True)
    assert (name, grade) == ("client:reads", "PASS")
    assert "1 namespace(s): coding" in detail
    assert "repositories: org/ch (2 branches)" in detail
    assert "not included: org/private" in detail and "no direct grant" in detail
    assert calls == ["code.repos"]


def test_reads_line_asks_code_repos_only_when_a_repository_row_exists() -> None:
    def post_json(*_a: Any, **_k: Any):  # pragma: no cover - must not be called
        raise AssertionError("code.repos must not be asked without a repository row")

    name, grade, detail = dc.reads_check(
        "https://loom.test",
        TOKEN,
        {"org": "acme"},
        [{"namespace": "coding", "role": "writer", "status": "active"}],
        post_json,
        True,
    )
    assert grade == "PASS" and detail == "reads 1 namespace(s): coding"
    skipped = dc.reads_check("https://loom.test", TOKEN, {}, [], post_json, False)
    assert skipped[1] == "WARN" and "check auth first" in skipped[2]


@pytest.mark.parametrize("namespace", ["", "team-x"])
def test_an_agent_is_checked_for_no_one_against_the_doctors_server(
    tmp_path: Path, namespace: str
) -> None:
    # A person's saved token and namespace sit beside the agent: none is used,
    # and the hint names the URL the doctor resolved (the config file's here).
    (tmp_path / ".loom").mkdir()
    (tmp_path / ".loom" / "config.json").write_text(
        json.dumps({"token": TOKEN, "namespace": "theirs", "url": "https://from-config"})
    )
    get_json, post_json, seen = _http()
    env = {"LOOM_CLIENT_ID": "ci", "LOOM_WORKLOAD_TOKEN": "proof"}
    if namespace:
        env["LOOM_NAMESPACE"] = namespace
    checks = dc.client_checks(
        _args(),
        get_json=get_json,
        post_json=post_json,
        home=tmp_path,
        env=env,
        tmp=tmp_path,
        now=NOW,
    )
    g = _grades(checks)
    assert g["client:token"] == "WARN"
    assert "loom call --server https://from-config namespace.list_mine" in _detail(
        checks, "client:token"
    )
    assert g["client:namespace"] == "WARN"
    where = "'team-x' (LOOM_NAMESPACE)" if namespace else "the exchanged token's namespace"
    assert "agent mode" in _detail(checks, "client:namespace")
    assert where in _detail(checks, "client:namespace")
    assert g["client:recording"] == g["client:reads"] == "WARN"
    assert all("check auth first" not in c[2] for c in checks if c[0].startswith("client:"))
    assert all(TOKEN not in str(call) for call in seen.values())


# ---- the commands a fix names ----


@pytest.mark.parametrize("reachable", [True, False], ids=["answers", "no answer"])
def test_a_doctor_run_prints_no_credential_of_its_server_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reachable: bool
) -> None:
    """Fails when a line of `loom doctor --client` holds the user name or the password
    of the address the doctor resolved: in the server's line, in a fix that names the
    address, or in the reason a request to it failed."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the doctor opened a connection")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    for folder in (".claude", ".codex"):
        (tmp_path / folder).mkdir()
    env = {
        "LOOM_BASE_URL": "https://robot:s3cret@loom.test",
        "LOOM_CLIENT_ID": "ci",
        "LOOM_WORKLOAD_TOKEN": "proof",
    }
    get_json, post_json, _ = _http()
    if not reachable:
        get_json, post_json = _client.get_json, _client.post_op
    checks = dc.client_checks(
        _args(),
        get_json=get_json,
        post_json=post_json,
        home=tmp_path,
        env=env,
        tmp=tmp_path,
        now=NOW,
    )
    text = "\n".join(" ".join(check) for check in checks)
    assert "s3cret" not in text and "robot" not in text
    assert _grades(checks)["client:server"] == ("PASS" if reachable else "FAIL")
    assert "https://loom.test" in _detail(checks, "client:server")
    assert "`loom call --server https://loom.test namespace.list_mine`" in _detail(
        checks, "client:token"
    )
    assert "points at https://loom.test" in _detail(checks, "client:claude-code:mcp")
    assert "<server-url>/mcp?toolset=coding" in _detail(checks, "client:claude-code:plugin")


def test_an_address_no_request_can_be_built_from_fails_the_server_line(tmp_path: Path) -> None:
    """Fails when an address the transport refuses to build a request from ends the
    client checks with the transport's error, which quotes the address whole."""
    env = {"LOOM_BASE_URL": "//robot:s3cret@loom.test", "LOOM_API_KEY": TOKEN}
    checks = dc.client_checks(
        _args(),
        get_json=_client.get_json,
        post_json=_client.post_op,
        home=tmp_path,
        env=env,
        tmp=tmp_path,
        now=NOW,
    )
    text = "\n".join(" ".join(check) for check in checks)
    assert _grades(checks)["client:server"] == "FAIL"
    assert "s3cret" not in text and "robot" not in text


def test_an_install_fix_wires_the_server_and_the_token_the_doctor_checked(
    tmp_path: Path,
) -> None:
    """Fails when the `loom install` a fix names leaves out the `--server-url` the doctor
    was given, or lets a shell run it with another token than the one the doctor
    checked: run as printed it would wire the server and the token this machine
    resolves. Fails too when a run given neither prints an option."""
    (tmp_path / ".claude").mkdir()
    get_json, post_json, _ = _http()

    def fix(**given: Any) -> str:
        checks = dc.client_checks(
            _args(**given),
            get_json=get_json,
            post_json=post_json,
            home=tmp_path,
            env={"LOOM_API_KEY": TOKEN},
            tmp=tmp_path,
            now=NOW,
        )
        return _detail(checks, "client:claude-code:mcp").rsplit(" or ", 1)[1]

    assert fix() == "`loom install --client claude-code`."
    other = _jwt(sub="eve", org="acme", namespaces=["coding"], exp=NOW + 30 * 86400)
    assert fix(server_url="https://staging.test", token=other) == (
        "`loom install --client claude-code --server-url https://staging.test --token '<token>'`."
    )
    assert fix(server_url="https://robot:s3cret@staging.test") == (
        "`loom install --client claude-code --server-url '<server-url>'`."
    )


def test_a_fix_names_the_entry_it_replaces_as_one_word(tmp_path: Path) -> None:
    """Fails when the `loom install` a fix names leaves out the name of the entry it
    replaces, splits a name that holds a space into two words, or prints a name that
    begins with a dash as a word of its own, which the parser reads as an option."""
    (tmp_path / ".claude").mkdir()
    stale = _jwt(sub="bob", org="acme", exp=NOW - 3600)
    entry = {"url": "https://loom.test/mcp", "headers": {"Authorization": f"Bearer {stale}"}}
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"my loom": entry}}))
    checks = dc.claude_code_checks(tmp_path, "https://loom.test", now=NOW, env={})
    command = _detail(checks, "client:claude-code:mcp-token").split("`")[3]
    assert shlex.split(command) == [
        "loom",
        "install",
        "--client",
        "claude-code",
        "--name",
        "my loom",
        "--token",
        "<token>",
    ]
    [(_, _, detail)] = dc.codex_limits_check([("-staging", {})])
    assert shlex.split(detail.split("`")[1]) == [
        "loom",
        "install",
        "--client",
        "codex",
        "--name=-staging",
    ]
