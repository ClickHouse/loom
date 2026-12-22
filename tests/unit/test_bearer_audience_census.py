"""An audience-bound token is served only by a route that keeps its answer to the
audience: every `verify_bearer_header` call refuses the token (`audience="refuse"`, the
default) unless it is listed here with how the route keeps to it, and every other module
that verifies a token itself is listed with how it treats the token."""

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

# The modules that call `authenticate_token` rather than `verify_bearer_header`.
VERIFIES_ITSELF = {
    "server/auth/bearer.py": "`verify_bearer_header` and its own `verify_bearer`",
    "server/auth/routes.py": "whoami answers no content, and names the token's audience",
    "server/health.py": "answers an audience-bound token as an anonymous caller",
    "server/identity/app/scim_groups.py": "refuses the token 403 `audience_unsupported`",
    "server/transport/mcp_auth.py": (
        "MCP binds the audience on `tools/call` and refuses the token on `resources/read` "
        "and `prompts/get`"
    ),
    "server/transport/tenancy_gate.py": (
        "reads the token's org to pick the cell; the route behind it verifies the token again"
    ),
}


@functools.cache
def _calls() -> dict[str, dict[str, list[ast.Call]]]:
    """The calls under `server/` of `verify_bearer_header` and `authenticate_token`, by
    name and then by module."""
    found: dict[str, dict[str, list[ast.Call]]] = {
        "verify_bearer_header": {},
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


def _modes() -> dict[str, set[str]]:
    return {
        path: {
            next(
                (ast.literal_eval(k.value) for k in call.keywords if k.arg == "audience"),
                "refuse",
            )
            for call in calls
        }
        for path, calls in _calls()["verify_bearer_header"].items()
    }


def test_only_the_listed_routes_serve_an_audience_bound_token() -> None:
    modes = _modes()
    routes = {path for path, held in modes.items() if "route" in held}
    assert routes == set(ROUTE), (
        "a route that serves an audience-bound token keeps its answer to the audience, and "
        "is listed in ROUTE with how"
    )
    assert len(modes) > len(ROUTE), "the other routes refuse the token"


def test_every_module_that_verifies_a_token_itself_is_listed() -> None:
    assert set(_calls()["authenticate_token"]) == set(VERIFIES_ITSELF), (
        "a module that verifies a token without `verify_bearer_header` refuses an "
        "audience-bound token or keeps its answer to the audience, and is listed in "
        "VERIFIES_ITSELF with how"
    )
