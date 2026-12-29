# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""One live operation with two typed parameters answers alike on every surface, through
the real HTTP router and MCP endpoint in this process, against a registered source on the
test's own ClickHouse: `POST /v1/live.query`, `agent.call`, `agent.live.query`,
`loom call live.query`, `loom live query` and MCP `loom_query` give the same rows, the same
receipt digest and, for a missing parameter, the same fix, which `loom live query` prints
as its text. A reader of another namespace or another org is answered as for an address
that names nothing, on every surface, and a server without a route for the op leaves
`agent.live.query` and `loom live query` refused.

Each test registers a source of its own: the server in this process is patched through
the test's own `monkeypatch`, and the source's ClickHouse users and table are dropped when
the test ends (`live_targets`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration import _catalog, _in_process
from tests.integration._cli_in_process import answer_here, run_cli, served_by
from tests.integration._live_targets import LiveTargets, live_targets, post, token  # noqa: F401
from tests.integration._resources import unique_org
from tests.integration.fixtures_live import (  # noqa: F401 — fixture reuse
    API_ERRORS,
    NAME,
    NAMESPACE,
    OPERATION,
    PARAMS,
    admin_token,
    in_thread,
    live_app,
    registered,
)

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

SURFACES = ("http", "python_call", "python_live", "loom_call", "loom_live_query", "mcp_loom_query")
# The fields of a call's answer every surface carries alike.
COMPARED = ("id", "op", "status", "reason", "rows", "columns", "constants", "rewrite")
# The fields of a call that hold what the source returned: no surface trims inside them.
AS_SENT = ("rows", "columns", "constants")


async def _parity_source(
    app: httpx.AsyncClient, mint: Any, targets: LiveTargets
) -> tuple[str, str, str]:
    """The parity source, registered in a new org: the org, the address of its operation
    and a viewer's token."""
    org = unique_org("live-parity")
    admin = admin_token(mint, org)
    source = await registered(
        app, admin, org, NAMESPACE, name=NAME, spec="spec_parity.json", targets=targets
    )
    [address] = [op["address"] for op in source["operations"]]
    return org, address, token(mint, org, NAMESPACE, "viewer")


async def _surfaces(
    app: httpx.AsyncClient,
    org: str,
    namespace: str,
    bearer: str,
    calls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> dict[str, tuple[dict[str, Any], str]]:
    """Each surface's answer to `calls` as `bearer`, and what it printed on standard
    error; `loom live query` sends the calls as written with `--calls-json`. The SDK and
    the CLI reach `app` through the forwarder the test set up (`served_by`), which sends
    each request with the bearer it carries."""
    from loom import Agent

    body = {"org": org, "calls": calls}
    out: dict[str, tuple[dict[str, Any], str]] = {}
    r = await post(app, bearer, "live.query", body)
    assert r.status_code == 200, r.text[:800]
    out["http"] = (r.json(), "")

    monkeypatch.setenv("LOOM_API_KEY", bearer)  # the CLI's key

    def agent() -> Agent:
        return Agent(
            org=org,
            namespace=namespace,
            agent="parity",
            api_key=bearer,
            base_url="http://test",
        )

    async def call() -> dict[str, Any]:
        async with agent() as a:
            answered: dict[str, Any] = await a.call("live.query", body)
            return answered

    async def live() -> dict[str, Any]:
        async with agent() as a:
            return await a.live.query(calls=calls)

    out["python_call"] = (await in_thread(call), "")
    out["python_live"] = (await in_thread(live), "")
    argv = ["call", "live.query", "--data", json.dumps(body), "--org", org]
    code, printed, err = await run_cli(argv, capsys)
    assert code == 0, err[:800]
    out["loom_call"] = (json.loads(printed), err)
    sent = tmp_path / "calls.json"
    sent.write_text(json.dumps(calls), encoding="utf-8")
    argv = ["live", "query", "--calls-json", str(sent), "--json", "--org", org]
    code, printed, err = await run_cli(argv, capsys)
    assert code in (0, 1), err[:800]
    out["loom_live_query"] = (json.loads(printed), err)
    shown = await _catalog.mcp(app, bearer, "loom_query", {"calls": calls}, "?toolset=context")
    out["mcp_loom_query"] = (shown, "")
    assert set(out) == set(SURFACES)
    return out


def _kept(value: Any) -> Any:
    """`value` without the members MCP's lean answer leaves out: a null, an empty list
    and an empty object, at any depth."""
    if isinstance(value, dict):
        kept = {k: _kept(v) for k, v in value.items()}
        return {k: v for k, v in kept.items() if v not in (None, [], {})}
    if isinstance(value, list | tuple):
        return [_kept(v) for v in value]
    return value


def _calls(out: dict[str, tuple[dict[str, Any], str]]) -> dict[str, list[dict[str, Any]]]:
    """Each surface's calls, by the fields every surface carries alike. What the source
    returned (`AS_SENT`) is compared as sent, an unset or empty field left out on every
    surface; the rest as `_kept`."""
    return {
        surface: [
            {
                **_kept(
                    {
                        **{k: call.get(k) for k in COMPARED if k not in AS_SENT},
                        "digest": (call.get("receipt") or {}).get("digest"),
                    }
                ),
                **{k: call[k] for k in AS_SENT if call.get(k)},
            }
            for call in answer["calls"]
        ]
        for surface, (answer, _) in out.items()
    }


async def test_every_surface_answers_the_same_rows_and_digest(
    live_app: httpx.AsyncClient,
    live_targets: LiveTargets,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a surface answers other rows, columns or receipt digest than HTTP, or
    the digest is not the one the rows the reply carries recompute."""
    from server.live.domain.receipts import result_digest

    org, address, viewer = await _parity_source(live_app, mint_test_token, live_targets)
    answer_here(served_by(live_app), monkeypatch, tmp_path)
    calls = [{"id": "c0", "op": address, "params": PARAMS}]
    out = await _surfaces(live_app, org, NAMESPACE, viewer, calls, monkeypatch, tmp_path, capsys)

    [http] = out["http"][0]["calls"]
    assert http["status"] == "ok", http
    columns = [tuple(c) for c in http["columns"]]
    assert columns == [("service", "String"), ("n", "UInt64")]
    [row] = http["rows"]
    assert row["service"] == "api" and int(row["n"]) == API_ERRORS
    receipt = http["receipt"]
    ordered = [[r[name] for name, _ in columns] for r in http["rows"]]
    assert receipt["digest"] == result_digest(
        receipt["op"], receipt["params_digest"], columns, ordered
    )
    seen = _calls(out)
    assert seen == dict.fromkeys(SURFACES, seen["http"])


async def test_a_missing_parameter_gets_the_same_fix_on_every_surface(
    live_app: httpx.AsyncClient,
    live_targets: LiveTargets,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a surface answers a call without `since` otherwise than HTTP's
    `param_invalid` and its rewrite, or `loom live query` leaves the rewrite's text off
    standard error, or the answer off standard output, or exits 0."""
    org, address, viewer = await _parity_source(live_app, mint_test_token, live_targets)
    answer_here(served_by(live_app), monkeypatch, tmp_path)
    calls = [{"id": "c0", "op": address, "params": {"service": "api"}}]
    out = await _surfaces(live_app, org, NAMESPACE, viewer, calls, monkeypatch, tmp_path, capsys)

    [http] = out["http"][0]["calls"]
    assert (http["status"], http["reason"]) == ("refused", "param_invalid"), http
    assert http["rewrite"]["param"] == "since" and http["rewrite"]["text"]
    seen = _calls(out)
    assert seen == dict.fromkeys(SURFACES, seen["http"])
    assert http["rewrite"]["text"] in out["loom_live_query"][1]

    # The address form prints the answer on standard output and the fix on standard
    # error, then exits 1, from one run.
    argv = ["live", "query", address, "service=api", "--json", "--org", org]
    code, printed, err = await run_cli(argv, capsys)
    assert code == 1
    [call] = json.loads(printed)["calls"]
    assert call["rewrite"] == http["rewrite"]
    assert http["rewrite"]["text"] in err


async def test_a_reader_of_another_namespace_or_org_reads_no_operation(
    live_app: httpx.AsyncClient,
    live_targets: LiveTargets,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a token of another namespace of the org, or of another org, gets
    anything but the answer of an address that names nothing, on any surface, or a close
    match from the namespace it cannot read."""
    org, address, viewer = await _parity_source(live_app, mint_test_token, live_targets)
    answer_here(served_by(live_app), monkeypatch, tmp_path)
    calls = [{"id": "c0", "op": address, "params": PARAMS}]
    missing = [{"id": "c0", "op": f"{NAMESPACE}/{NAME}/no_such_op", "params": PARAMS}]
    other = unique_org("live-other")
    shapes = {}
    # A viewer of another namespace of the org, and one of the source's namespace name in
    # another org, each asking in its own org.
    for label, (asked_org, namespace) in {
        "namespace": (org, "elsewhere"),
        "org": (other, NAMESPACE),
    }.items():
        bearer = token(mint_test_token, asked_org, namespace, "viewer")
        out = await _surfaces(
            live_app, asked_org, namespace, bearer, calls, monkeypatch, tmp_path, capsys
        )
        for surface, [call] in _calls(out).items():
            assert (call["status"], call["reason"]) == ("not_found", "unknown_operation"), (
                label,
                surface,
                call,
            )
            assert not call["rewrite"].get("operations"), (label, surface)
            assert "rows" not in call and "digest" not in call, (label, surface)
        shapes[label] = sorted(out["http"][0]["calls"][0])
    # A missing name of a namespace the reader reads answers the same shape.
    answered = await post(live_app, viewer, "live.query", {"org": org, "calls": missing})
    assert answered.status_code == 200, answered.text[:800]
    [call] = answered.json()["calls"]
    assert (call["status"], call["reason"]) == ("not_found", "unknown_operation")
    assert shapes == dict.fromkeys(shapes, sorted(call))


async def test_a_server_without_the_op_leaves_the_sdk_and_the_cli_refused(
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when `agent.live.query` against a server with no route for the op returns
    instead of raising the SDK's error for it, or `loom live query` exits otherwise than 1
    with its line saying the server does not support the op. No source is needed: the
    server answers the route it lacks before any handler runs."""
    from loom import Agent
    from loom.errors import NotFound

    org = unique_org("live-older")
    viewer = token(mint_test_token, org, NAMESPACE, "viewer")
    address = f"{NAMESPACE}/{NAME}/{OPERATION}"
    async with _in_process.served(monkeypatch, without={"live.query"}) as older:
        answer_here(served_by(older), monkeypatch, tmp_path, token=viewer)

        async def live() -> dict[str, Any]:
            async with Agent(
                org=org,
                namespace=NAMESPACE,
                agent="parity",
                api_key=viewer,
                base_url="http://test",
            ) as a:
                return await a.live.query(calls=[{"op": address, "params": PARAMS}])

        with pytest.raises(NotFound) as refused:
            await in_thread(live)
        assert (refused.value.status, refused.value.code) == (404, "UNKNOWN_OP")
        params = [f"{name}={value}" for name, value in PARAMS.items()]
        argv = ["live", "query", address, *params, "--org", org]
        code, printed, err = await run_cli(argv, capsys)
    assert (code, printed) == (1, "")
    assert "loom live query: this server does not support live.query; nothing was read" in err
