"""The shared route walk (`tests/unit/served_routes.py`) reads every route the server
serves, the routes of a router a setting attaches included, and the declared body of each
route that is not an op route."""

from __future__ import annotations

import sys

from fastapi import APIRouter
from fastapi.routing import APIRoute

from server.insights.app.admin_models import SettingsHistoryInput
from tests.unit.served_routes import every_route, flattened, route_bodies


def test_flattened_puts_each_included_routers_routes_in_its_place() -> None:
    """Fails when the walk yields an included router whole, whose routes a test that
    reads every route would then miss."""
    from server.main import app

    assert any(getattr(r, "original_router", None) is not None for r in app.routes)
    routes = list(flattened(app.routes))
    assert not [r for r in routes if getattr(r, "original_router", None) is not None]
    assert "/v1/admin/settings.history" in {r.path for r in routes if isinstance(r, APIRoute)}


def test_every_route_holds_the_routes_of_each_router_the_server_builds() -> None:
    """Fails when a module of the server builds a router whose routes the walk misses: one
    attached only where a setting is on that `attached_by_a_setting` does not name, whose
    routes no test that reads every route would then see. It judges the modules the app
    and that list import, so a router in a module only a setting's branch imports is seen
    only where another test imported it."""
    walked = {id(route) for route in every_route()}  # imports the app, and so each router
    missed = sorted(
        f"{name}.{attribute}"
        for name, module in list(sys.modules.items())
        if name.startswith("server.") and module is not None
        for attribute, value in list(vars(module).items())
        if isinstance(value, APIRouter) and any(id(r) not in walked for r in value.routes)
    )
    assert not missed, f"routers the walk does not read: {', '.join(missed)}"


def test_route_bodies_reads_an_admin_routes_body() -> None:
    """Fails when an admin route's body, which no op declares, is missed."""
    assert route_bodies()["POST /v1/admin/settings.history"].annotation is SettingsHistoryInput
