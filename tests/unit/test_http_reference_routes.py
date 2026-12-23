"""`docs/reference/http-api.md` lists every route the server serves that is not an op
route. A route with no row in a table under "Routes" fails here by its method and path,
the routes of a router a setting attaches included, so a change that adds a route adds
its row; a row whose route is gone fails too."""

from __future__ import annotations

import re
from pathlib import Path

from server.identity.app.dashboard_routes import PAGE_SEGMENTS
from server.operations.registry import ALL_OPERATIONS
from tests.unit._docs_tables import cells, section
from tests.unit.served_routes import every_route

PAGE = Path(__file__).resolve().parents[2] / "docs/reference/http-api.md"

# How a row names a route, in its first cell: the method and the path in one code span
# (`GET /v1/health`). A path served under several methods may give the earlier ones a
# span each, joined by a slash (`GET`/`POST /oauth/device`). A query string after the
# path is not part of it.
_NAMED = re.compile(r"((?:`[A-Z]+`/)*)`([A-Z]+) (/[^`?\s]*)[^`]*`")

# The row that stands for every op route.
OP_ROW = "POST /v1/<operation>"

_PAGES = "one route per first path segment the dashboard serves, and one for the paths under it"
# A served route with no row of its own → the row entry that stands for it, and why.
COVERED: dict[str, tuple[str, str]] = {
    "GET /docs/oauth2-redirect": (
        "GET /docs",
        "the page Swagger UI returns to in an OAuth flow, which the framework adds with "
        "`/docs`; the spec declares no scheme, so nothing sends a browser there",
    ),
    "GET /me/": ("GET /me", "answers 404, so that `/me` alone is the landing page"),
    "* /assets": ("GET /assets/*", "one mount for every file of the built bundle"),
    **{
        f"GET /{segment}{deeper}": ("GET /{page}", _PAGES)
        for segment in PAGE_SEGMENTS
        for deeper in ("", "/{rest:path}")
    },
}


def _listed() -> set[str]:
    """`"<METHOD> <path>"` of every route a row under "Routes" names in its first cell."""
    named: set[str] = set()
    for line in section(PAGE, "## Routes").splitlines():
        if not line.startswith("|"):
            continue
        for earlier, method, path in _NAMED.findall(cells(line)[0]):
            named |= {f"{m} {path}" for m in (*re.findall("[A-Z]+", earlier), method)}
    return named


def _served() -> set[str]:
    """`"<METHOD> <path>"` of every route that is not an op route. A `HEAD` the framework
    answers on a `GET` route is not a route of its own, and a route with no method list (a
    mount) is named `* <path>`."""
    op_paths = {op.http_path for op in ALL_OPERATIONS}
    served: set[str] = set()
    for route in every_route():
        methods = set(getattr(route, "methods", None) or {"*"})
        if "GET" in methods:
            methods.discard("HEAD")
        if route.path not in op_paths:
            served |= {f"{method} {route.path}" for method in methods}
    return served


def test_every_route_that_is_not_an_op_route_has_a_row() -> None:
    """Fails when the server serves a route no row under "Routes" names by its method and
    path: give it a row, or, for a route another row stands for, a line of `COVERED`."""
    missing = sorted(_served() - _listed() - set(COVERED))
    assert not missing, f"{PAGE.name} has no row for: {', '.join(missing)}"


def test_every_row_names_a_route_the_server_serves() -> None:
    """Fails when a row names a method and path no route serves: a route that is gone, or
    a path the row misspells. The op row and the entries that stand for other routes are
    the only patterns."""
    ops = {f"POST {op.http_path}" for op in ALL_OPERATIONS}
    patterns = {OP_ROW} | {entry for entry, _ in COVERED.values()}
    unserved = sorted(_listed() - _served() - ops - patterns)
    assert not unserved, f"{PAGE.name} lists routes the server does not serve: {unserved}"


def test_covered_names_only_served_routes_that_have_no_row() -> None:
    """Fails when `COVERED` names a route the server no longer serves or one the page
    lists by now, or stands a route behind a row entry the page does not have."""
    listed = _listed()
    gone = sorted(set(COVERED) - _served())
    assert not gone, f"COVERED names routes the server does not serve: {', '.join(gone)}"
    rows = sorted(set(COVERED) & listed)
    assert not rows, f"COVERED names routes {PAGE.name} lists: {', '.join(rows)}"
    absent = sorted({entry for entry, _ in COVERED.values()} - listed)
    assert not absent, f"{PAGE.name} has no row entry: {', '.join(absent)}"
