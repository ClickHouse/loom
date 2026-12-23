"""The routes the server serves, for the tests that read every route: the app's routes
with each included router's own in its place (`flattened`), which hold only the routers
the test's settings attach, and the declared body of each route that is not an op route,
the routers a setting attaches included (`route_bodies`)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from fastapi.routing import APIRoute
from pydantic.fields import FieldInfo

from server.operations.registry import ALL_OPERATIONS


def flattened(routes: list[Any]) -> Iterator[Any]:
    """`routes` with each included router's own routes in its place."""
    for route in routes:
        included = getattr(route, "original_router", None)
        yield from flattened(included.routes) if included is not None else (route,)


def route_bodies() -> dict[str, FieldInfo]:
    """The declared body of every route of the server that is not an op route, by
    `"<METHODS> <path>"`. A router a setting attaches is read from its router, since the
    app holds it only where that setting is on."""
    from server.auth import device, oauth, platform_signin, scim_routes
    from server.identity.app import agent_claim, password_link
    from server.main import app

    op_paths = {op.http_path for op in ALL_OPERATIONS}
    attached_by_a_setting = (
        oauth.router,
        oauth.connect_router,
        platform_signin.router,
        device.router,
        agent_claim.router,
        password_link.router,
        scim_routes.router,
    )
    by_setting = [route for router in attached_by_a_setting for route in router.routes]
    served = flattened([*app.routes, *by_setting])
    return {
        f"{','.join(sorted(route.methods))} {route.path}": route.body_field.field_info
        for route in served
        if isinstance(route, APIRoute) and route.path not in op_paths and route.body_field
    }
