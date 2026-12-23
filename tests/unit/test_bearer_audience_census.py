"""An audience, a token's or the `X-Loom-Audience` header's, is served only by a route
that keeps its answer to it: a route calls `verify_bearer_header` itself only when it is
listed here with how it keeps to it, every other route calls `verify_request_bearer`,
which refuses both, and every other module that verifies a token itself is listed with
how it treats the token. A bot that must name an audience is refused by every such other
route that serves content (`serves_content=True`), so each other one is listed with why it
answers no content."""

from __future__ import annotations

import ast
import functools
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

ROUTE = {
    "server/transport/http.py": "the op endpoint binds the audience at its gate",
    "server/knowledge/app/download_routes.py": "the download binds the audience itself",
    "server/assistant/app/routes.py": "the chat route refuses an audience with its outcome",
}

SERVES_CONTENT = {
    "server/tasks/app/watch_routes.py": "the watch stream serves task events and takes no audience",
}

NO_CONTENT = {
    "server/identity/app/me_routes.py": "the caller's default namespace, names and sharing counts",
    "server/identity/app/me_callers.py": "the caller's own sessions and devices",
    "server/identity/app/me_service_accounts.py": "the caller's tokens and service accounts",
    "server/insights/app/admin_routes.py": "operator state for platform and org admins",
    "server/knowledge/app/connection_routes.py": "a source connection's sign-in flow",
    "server/knowledge/app/upload_routes.py": "an upload writes and answers its receipt",
}

# The modules that call `authenticate_token` rather than `verify_bearer_header`.
VERIFIES_ITSELF = {
    "server/auth/bearer.py": "`verify_bearer_header` and its own `verify_bearer`",
    "server/auth/routes.py": "whoami answers no content, and names the token's audience",
    "server/health.py": (
        "answers an audience-bound token, or any token sent with the header, as an anonymous caller"
    ),
    "server/identity/app/scim_groups.py": (
        "refuses the token and the header 403 `audience_unsupported` once the token is verified"
    ),
    "server/transport/mcp_auth.py": (
        "MCP binds the token's audience on `tools/call`, refuses the token on "
        "`resources/read` and `prompts/get`, and refuses a request that sends the header"
    ),
    "server/transport/tenancy_gate.py": (
        "reads the token's org to pick the cell; the route behind it verifies the token again"
    ),
}


@functools.cache
def _calls() -> dict[str, dict[str, list[ast.Call]]]:
    """The calls under `server/` of `verify_bearer_header`, `verify_request_bearer` and
    `authenticate_token`, by name and then by module."""
    found: dict[str, dict[str, list[ast.Call]]] = {
        "verify_bearer_header": {},
        "verify_request_bearer": {},
        "authenticate_token": {},
    }
    for path in sorted((ROOT / "server").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            if name in found:
                found[name].setdefault(str(path.relative_to(ROOT)), []).append(node)
    return found


def _mode(call: ast.Call) -> str:
    return next((ast.literal_eval(k.value) for k in call.keywords if k.arg == "audience"), "refuse")


def _serves_content(call: ast.Call) -> bool:
    return any(k.arg == "serves_content" and ast.literal_eval(k.value) for k in call.keywords)


def test_only_a_listed_route_calls_verify_bearer_header() -> None:
    """`verify_bearer_header` reads no `X-Loom-Audience` header, so only a route that keeps
    its answer to the audience (`audience="route"`) calls it; every other route calls
    `verify_request_bearer`, which refuses the token and the header."""
    calls = {
        path: held
        for path, held in _calls()["verify_bearer_header"].items()
        if path != "server/auth/bearer.py"
    }
    assert set(calls) == set(ROUTE), (
        "a route that keeps its answer to an audience is listed in ROUTE with how"
    )
    assert {_mode(call) for held in calls.values() for call in held} == {"route"}
    assert _calls()["verify_request_bearer"], "the other routes refuse both"


def test_every_module_that_verifies_a_token_itself_is_listed() -> None:
    assert set(_calls()["authenticate_token"]) == set(VERIFIES_ITSELF), (
        "a module that verifies a token without `verify_bearer_header` refuses an "
        "audience-bound token or keeps its answer to the audience, and is listed in "
        "VERIFIES_ITSELF with how"
    )


def test_every_refusing_route_says_whether_it_serves_content() -> None:
    """Fails when a route outside the op endpoint is added, or starts or stops serving
    content, without a decision whether a bot that must name an audience may use it."""
    refusing = {
        (path, _serves_content(call))
        for path, held in _calls()["verify_request_bearer"].items()
        for call in held
    }
    assert {path for path, content in refusing if content} == set(SERVES_CONTENT)
    assert {path for path, content in refusing if not content} == set(NO_CONTENT), (
        "a refusing route that serves content passes serves_content=True and is listed in "
        "SERVES_CONTENT; one that answers none is listed in NO_CONTENT with why"
    )
