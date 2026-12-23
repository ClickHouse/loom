"""The shared route walk (`tests/unit/served_routes.py`) reads every route the server
serves and the declared body of each route that is not an op route."""

from __future__ import annotations

from fastapi.routing import APIRoute

from server.insights.app.admin_models import SettingsHistoryInput
from server.operations.registry import ALL_OPERATIONS
from tests.unit.served_routes import flattened, route_bodies


def test_flattened_puts_each_included_routers_routes_in_its_place() -> None:
    """Fails when the walk yields an included router whole, whose routes a test that
    reads every route would then miss."""
    from server.main import app

    assert any(getattr(r, "original_router", None) is not None for r in app.routes)
    routes = list(flattened(app.routes))
    assert not [r for r in routes if getattr(r, "original_router", None) is not None]
    assert "/v1/admin/settings.history" in {r.path for r in routes if isinstance(r, APIRoute)}


def test_route_bodies_reads_the_routes_outside_the_registry_alone() -> None:
    """Fails when an op route's body is read as a route's, or an admin route's body, which
    no op declares, is missed."""
    bodies = route_bodies()
    op_paths = {op.http_path for op in ALL_OPERATIONS}
    assert not [key for key in bodies if key.split(" ", 1)[1] in op_paths]
    assert bodies["POST /v1/admin/settings.history"].annotation is SettingsHistoryInput
