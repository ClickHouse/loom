"""An audience-bound token is served only by a route that keeps its answer to the
audience: every `verify_bearer_header` call refuses the token (`audience="refuse"`, the
default) unless it is listed here with how the route keeps to it."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

ROUTE = {
    "server/transport/http.py": "the op endpoint binds the audience at its gate",
    "server/knowledge/app/download_routes.py": "the download binds the audience itself",
    "server/assistant/app/routes.py": "the chat route refuses an audience with its outcome",
}


def _modes() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            if name != "verify_bearer_header":
                continue
            mode = next(
                (ast.literal_eval(k.value) for k in node.keywords if k.arg == "audience"),
                "refuse",
            )
            found.setdefault(str(path.relative_to(ROOT)), set()).add(mode)
    return found


def test_only_the_listed_routes_serve_an_audience_bound_token() -> None:
    modes = _modes()
    routes = {path for path, held in modes.items() if "route" in held}
    assert routes == set(ROUTE), (
        "a route that serves an audience-bound token keeps its answer to the audience, and "
        "is listed in ROUTE with how"
    )
    assert len(modes) > len(ROUTE), "the other routes refuse the token"
